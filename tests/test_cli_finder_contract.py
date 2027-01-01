import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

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


@pytest.mark.parametrize("command,field,value",[
    ("big","min_mb",float("nan")),
    ("big","min_mb",float("inf")),
    ("big","min_mb",1e100),
    ("stale","days",float("nan")),
    ("stale","days",float("inf")),
])
def test_finder_invalid_numeric_threshold_reports_error_before_query(tmp_path,capsys,command,field,value):
    # A real in-memory SQLite fixture exposes the conversion/binding failure,
    # without reading the user's filesystem or index.
    import sqlite3
    db,store,_=fixture(tmp_path)
    conn=sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE files(path,name,kind,size,mtime)")
    conn.execute("INSERT INTO files VALUES('fixture','fixture','text',1048576,1)")
    store.conn=conn
    args=SimpleNamespace(command=command,limit=10,json=True,**{field:value})
    try:
        with patch.object(cli,"_open_store",return_value=store) as open_store:
            assert cli._cmd_finder(args,IndexConfig(home=tmp_path),db)==2
        open_store.assert_not_called()
        captured=capsys.readouterr()
        assert "threshold" in captured.err
        assert not captured.out
    finally:
        conn.close()


def test_finder_accepts_finite_fractional_threshold(tmp_path,capsys):
    import sqlite3
    db,store,_=fixture(tmp_path)
    conn=sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE files(path,name,kind,size,mtime)")
    conn.executemany("INSERT INTO files VALUES(?,?,?,?,?)",[
        ("small","small","text",100,1),("large","large","text",1048576,1)
    ])
    store.conn=conn
    try:
        args=SimpleNamespace(command="big",min_mb=.5,limit=10,json=True)
        with patch.object(cli,"_open_store",return_value=store):
            assert cli._cmd_finder(args,IndexConfig(home=tmp_path),db)==0
        assert [row["name"] for row in json.loads(capsys.readouterr().out)]==["large"]
    finally:
        conn.close()

def test_dead_finder_stops_sql_scan_when_requested_limit_is_reached():
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE files(path,name,kind,size,mtime)")
    conn.executemany("INSERT INTO files VALUES(?,?,?,?,?)", [
        (f"fixture/{i}", f"{i}", "text", 1, 1.0) for i in range(500)
    ])
    steps = 0

    def count_step():
        nonlocal steps
        steps += 1
        return 0

    conn.set_progress_handler(count_step, 1)
    try:
        # Simulated missing path status: no filesystem access.
        with patch.object(finders, "_is_missing", return_value=True) as missing:
            rows = finders.dead_paths(conn, limit=1)
        assert [row.path for row in rows] == ["fixture/0"]
        assert missing.call_count == 1
        # The query has no ORDER BY or filtering; it only needs the first row.
        # Reading the complete table here incurs thousands of SQLite steps.
        assert steps < 100
    finally:
        conn.close()
