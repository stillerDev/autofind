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


def test_config_reports_effective_defaults_and_settings(tmp_path,capsys):
    config=IndexConfig(home=tmp_path)
    assert _cmd_config(SimpleNamespace(key="excluded_dirs",value=None),config)==0
    assert json.loads(capsys.readouterr().out)==sorted(config.excluded_dirs)
    assert _cmd_config(SimpleNamespace(key=None,value=None),config)==0
    data=json.loads(capsys.readouterr().out)
    assert data["excluded_dirs"]==sorted(config.excluded_dirs)
    assert data["content_skip_over_mb"]==config.content_skip_over_mb
    assert data["start_minimized"] is False


def test_content_skip_over_mb_rejects_value_the_index_would_ignore(tmp_path,capsys):
    from core.config import MAX_FILE_BYTES
    config=IndexConfig(home=tmp_path)
    limit=MAX_FILE_BYTES//(1024*1024)
    assert _cmd_config(SimpleNamespace(key="content_skip_over_mb",value=str(limit+1)),config)==2
    assert not (tmp_path/"settings.json").exists()
    assert _cmd_config(SimpleNamespace(key="content_skip_over_mb",value=str(limit)),config)==0
    assert IndexConfig(home=tmp_path).content_skip_over_mb==limit


def test_native_geometry_overflow_is_repaired_before_setting_minimize(tmp_path,capsys):
    config=IndexConfig(home=tmp_path)
    native=tmp_path/"window.txt"
    native.write_text("2147483648 0 920 720 0 1 0",encoding="utf-8")
    assert _cmd_config(SimpleNamespace(key="start_minimized",value=None),config)==0
    assert json.loads(capsys.readouterr().out) is False
    assert _cmd_config(SimpleNamespace(key="start_minimized",value="on"),config)==0
    assert native.read_text(encoding="utf-8").split()==["0","0","920","720","0","1","0"]


def test_config_reports_explicit_empty_dirs_and_ignores_invalid_persisted_threshold(tmp_path,capsys):
    (tmp_path/"settings.json").write_text(json.dumps({"excluded_dirs":[],"content_skip_over_mb":99999}),encoding="utf-8")
    config=IndexConfig(home=tmp_path)
    assert _cmd_config(SimpleNamespace(key=None,value=None),config)==0
    data=json.loads(capsys.readouterr().out)
    assert data["excluded_dirs"]==[]
    assert data["content_skip_over_mb"]==0
