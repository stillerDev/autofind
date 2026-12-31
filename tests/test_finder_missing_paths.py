import os
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core import cli, finders
from core.config import IndexConfig
from core.store import Store


def test_dead_finder_omits_inaccessible_paths(tmp_path,monkeypatch):
    missing=str(tmp_path/"missing.txt")
    unavailable=str(tmp_path/"temporarily-unavailable.txt")
    with Store(tmp_path/"fixture.db") as store:
        store.record_name_only(missing,5,1.0,"","other")
        store.record_name_only(unavailable,5,1.0,"","other")
        store.commit()
        original=os.stat
        def stat(path,*args,**kwargs):
            if os.fspath(path)==unavailable:
                raise PermissionError("fixture: temporarily inaccessible")
            return original(path,*args,**kwargs)
        monkeypatch.setattr(finders.os,"stat",stat)
        assert [row.path for row in finders.dead_paths(store.conn)]==[missing]


def test_prune_dead_rechecks_paths_that_reappeared_since_report(tmp_path):
    path=tmp_path/"reappeared.txt"
    path.write_text("fixture",encoding="utf-8")
    with Store(tmp_path/"fixture.db") as store:
        fid=store.record_name_only(str(path),7,1.0,"","other")
        store.commit()
        old_report=[finders.Found(str(path),path.name,"other",7,1.0)]
        assert finders.prune_dead(store,old_report)==0
        assert int(store.get_file(str(path))["id"])==fid
        assert path.exists()


def test_verify_does_not_prune_unavailable_paths(tmp_path,capsys):
    db=tmp_path/"fixture.db"
    db.touch()
    missing=str(tmp_path/"missing.txt")
    unavailable=str(tmp_path/"temporarily-unavailable.txt")
    store=Mock()
    store.conn.execute.return_value.fetchall.return_value=[
        {"id":1,"path":missing,"size":5,"mtime":1.0},
        {"id":2,"path":unavailable,"size":5,"mtime":1.0},
    ]
    original=os.stat
    def stat(path,*args,**kwargs):
        if os.fspath(path)==unavailable:
            raise PermissionError("fixture: temporarily inaccessible")
        return original(path,*args,**kwargs)
    with patch.object(cli,"_open_store",return_value=store), \
            patch.object(cli.os,"stat",side_effect=stat), \
            patch.object(finders,"prune_dead",return_value=1) as prune:
        assert cli._cmd_verify(SimpleNamespace(prune=True),IndexConfig(home=tmp_path),db)==0
    assert [row.path for row in prune.call_args.args[1]]==[missing]
    output=capsys.readouterr().out
    assert "1 missing" in output and "1 unavailable" in output
