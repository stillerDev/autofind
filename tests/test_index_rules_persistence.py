import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from core import api, config


def fixture_handler(home):
    replies, failures = [], []
    handler = SimpleNamespace(
        config=SimpleNamespace(home=home),
        _json=replies.append,
        _error=lambda message,status=400:failures.append((message,status)),
    )
    return handler,replies,failures


def test_partial_root_update_preserves_global_exclusions(tmp_path):
    oldroot=str(tmp_path/"Old")
    newroot=str(tmp_path/"New")
    config.save_index_rules(tmp_path,{"roots":{oldroot:{"enabled":True}},"exclusions":["*.tmp"]})
    handler,replies,failures=fixture_handler(tmp_path)
    api.Handler._set_rules(handler,{"roots":{newroot:{"enabled":False}}})
    assert replies and not failures
    actual=config.read_index_rules(tmp_path)
    assert actual["exclusions"]==["*.tmp"]
    assert list(actual["roots"])==[newroot]
    api.Handler._set_exclusions(handler,{"exclusions":["*.bak"]})
    assert config.read_index_rules(tmp_path)["roots"]==actual["roots"]
    api.Handler._set_exclusions(handler,{"exclusions":[]})
    assert config.read_index_rules(tmp_path)["exclusions"]==[]


def test_partial_save_preserves_corrupted_unknown_rules_file(tmp_path):
    path=tmp_path/config.RULES_FILE
    path.write_text("{truncated",encoding="utf-8")
    before=path.read_bytes()
    handler,replies,failures=fixture_handler(tmp_path)
    api.Handler._set_rules(handler,{"roots":{str(tmp_path/"new"):{"enabled":True}}})
    assert not replies and failures
    assert path.read_bytes()==before


def test_rule_editors_are_not_told_damaged_file_is_empty(tmp_path):
    path=tmp_path/config.RULES_FILE
    path.write_text("{truncated",encoding="utf-8")
    handler,replies,failures=fixture_handler(tmp_path)
    api.Handler._rules_get(handler)
    api.Handler._exclusions(handler)
    assert not replies
    assert len(failures)==2
    assert all(status==500 for _,status in failures)
    assert config.read_index_rules(tmp_path)==config.empty_rules()


def test_failed_rule_replace_preserves_previous_file_and_no_staging_debris(tmp_path,monkeypatch):
    config.save_index_rules(tmp_path,{"roots":{},"exclusions":["*.tmp"]})
    target=tmp_path/config.RULES_FILE
    before=target.read_bytes()
    replace=Path.replace
    def blocked(source,destination):
        if destination==target:
            raise OSError("fixture: replace failed")
        return replace(source,destination)
    monkeypatch.setattr(Path,"replace",blocked)
    with pytest.raises(OSError,match="replace failed"):
        config.save_index_rules(tmp_path,{"exclusions":["*.bak"]})
    assert target.read_bytes()==before
    assert sorted(p.name for p in tmp_path.iterdir())==[config.RULES_FILE]


def test_concurrent_section_updates_merge_instead_of_overwriting(tmp_path,monkeypatch):
    oldroot=str(tmp_path/"Old")
    newroot=str(tmp_path/"New")
    config.save_index_rules(tmp_path,{"roots":{oldroot:{"enabled":True}},"exclusions":["*.tmp"]})
    target=tmp_path/config.RULES_FILE
    entered=threading.Event()
    release=threading.Event()
    second_replace=threading.Event()
    replace=Path.replace
    def delay_first(source,destination):
        if destination==target:
            if not entered.is_set():
                entered.set()
                if not release.wait(5):
                    raise OSError("fixture: timed out")
            else:
                second_replace.set()
        return replace(source,destination)
    monkeypatch.setattr(Path,"replace",delay_first)
    a,areplies,afailures=fixture_handler(tmp_path)
    b,breplies,bfailures=fixture_handler(tmp_path)
    first=threading.Thread(target=api.Handler._set_rules,args=(a,{"roots":{newroot:{"enabled":False}}}))
    second=threading.Thread(target=api.Handler._set_exclusions,args=(b,{"exclusions":["*.bak"]}))
    first.start()
    try:
        assert entered.wait(2)
        second.start()
        assert not second_replace.wait(.1)
    finally:
        release.set()
        first.join(5)
        if second.ident is not None:
            second.join(5)
    assert not first.is_alive() and not second.is_alive()
    assert areplies and breplies and not afailures and not bfailures
    final=config.read_index_rules(tmp_path)
    assert list(final["roots"])==[newroot]
    assert final["exclusions"]==["*.bak"]
