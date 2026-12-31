import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core import cli, finders
from core.config import IndexConfig


def fixture(tmp_path):
    db=tmp_path/"fixture.db"
    db.touch()
    store=Mock()
    row=finders.Found(path="fixture/missing.txt",name="missing.txt",kind="text",size=5,mtime=1.0)
    return db,store,row


def test_dead_zero_limit_is_not_implicitly_raised_to_one(tmp_path,capsys):
    db,store,row=fixture(tmp_path)
    cli_args=SimpleNamespace(command="dead",limit=0,prune=True,json=True)
    with patch.object(cli,"_open_store",return_value=store), \
            patch.object(finders,"dead_paths",side_effect=lambda _conn,limit:[row] if limit else []) as dead, \
            patch.object(finders,"prune_dead") as prune:
        assert cli._cmd_finder(cli_args,IndexConfig(home=tmp_path),db)==0
    dead.assert_called_once_with(store.conn,limit=0)
    prune.assert_not_called()
    assert json.loads(capsys.readouterr().out)==[]


def test_dead_json_with_prune_keeps_stdout_machine_readable(tmp_path,capsys):
    db,store,row=fixture(tmp_path)
    args=SimpleNamespace(command="dead",limit=1,prune=True,json=True)
    with patch.object(cli,"_open_store",return_value=store), \
            patch.object(finders,"dead_paths",return_value=[row]), \
            patch.object(finders,"prune_dead",return_value=1) as prune:
        assert cli._cmd_finder(args,IndexConfig(home=tmp_path),db)==0
    prune.assert_called_once_with(store,[row])
    captured=capsys.readouterr()
    assert json.loads(captured.out)[0]["name"]=="missing.txt"
    assert "pruned 1 dead paths" in captured.err


def test_negative_dead_limit_is_rejected_without_opening_store(tmp_path,capsys):
    db,store,row=fixture(tmp_path)
    args=SimpleNamespace(command="dead",limit=-1,prune=True,json=True)
    with patch.object(cli,"_open_store",return_value=store) as open_store, \
            patch.object(finders,"dead_paths",return_value=[row]), \
            patch.object(finders,"prune_dead"):
        assert cli._cmd_finder(args,IndexConfig(home=tmp_path),db)==2
    open_store.assert_not_called()
    assert "limit" in capsys.readouterr().err


def test_watch_status_does_not_report_invalid_pid_marker_as_running(tmp_path,capsys):
    db,store,_=fixture(tmp_path)
    store.get_meta.return_value='["fixture"]'
    marker=db.with_name(db.name+".watch")
    marker.write_text("invalid pid",encoding="utf-8")
    with patch.object(cli,"_open_store",return_value=store):
        assert cli._cmd_watch_status(SimpleNamespace(),IndexConfig(home=tmp_path),db)==0
    assert "watcher alive: unknown" in capsys.readouterr().out


def test_watch_status_distinguishes_confirmed_running_and_stale_pid(tmp_path,capsys):
    db,store,_=fixture(tmp_path)
    store.get_meta.return_value='["fixture"]'
    marker=db.with_name(db.name+".watch")
    marker.write_text("1234",encoding="utf-8")
    with patch.object(cli,"_open_store",return_value=store), \
            patch("psutil.pid_exists",side_effect=[True,False]) as exists:
        for expected in ("yes","no"):
            assert cli._cmd_watch_status(SimpleNamespace(),IndexConfig(home=tmp_path),db)==0
            assert f"watcher alive: {expected}" in capsys.readouterr().out
    assert exists.call_count==2


def test_watch_status_does_not_report_watcher_confirmed_when_probe_unavailable(tmp_path,capsys):
    db,store,_=fixture(tmp_path)
    store.get_meta.return_value='["fixture"]'
    marker=db.with_name(db.name+".watch")
    marker.write_text("1234",encoding="utf-8")
    with patch.object(cli,"_open_store",return_value=store), \
            patch("psutil.pid_exists",side_effect=OSError("probe unavailable")):
        assert cli._cmd_watch_status(SimpleNamespace(),IndexConfig(home=tmp_path),db)==0
    assert "watcher alive: unknown" in capsys.readouterr().out
