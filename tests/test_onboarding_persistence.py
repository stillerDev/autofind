from pathlib import Path
from types import SimpleNamespace

from core import api, config


def fixture_handler(home):
    replies, failures = [], []
    handler = SimpleNamespace(
        config=SimpleNamespace(home=home),
        _json=replies.append,
        _error=lambda message,status=400:failures.append((message,status)),
    )
    return handler,replies,failures


def test_onboarding_completion_reports_failed_write(tmp_path):
    home=tmp_path/"not-a-directory"
    home.write_text("fixture",encoding="utf-8")
    handler,replies,failures=fixture_handler(home)
    api.Handler._onboarding_done(handler)
    assert not replies and failures and failures[0][1]==500


def test_onboarding_reset_reports_failed_removal(tmp_path):
    flag=tmp_path/config.ONBOARDING_FILE
    flag.mkdir()
    handler,replies,failures=fixture_handler(tmp_path)
    api.Handler._onboarding_reset(handler)
    assert not replies and failures and failures[0][1]==500


def test_onboarding_replace_failure_does_not_destroy_original_marker(tmp_path,monkeypatch):
    target=tmp_path/config.ONBOARDING_FILE
    target.write_text('{"done": false}',encoding="utf-8")
    before=target.read_bytes()
    replace=Path.replace
    def blocked(source,destination):
        if destination==target:
            raise OSError("fixture: replace failed")
        return replace(source,destination)
    monkeypatch.setattr(Path,"replace",blocked)
    handler,replies,failures=fixture_handler(tmp_path)
    api.Handler._onboarding_done(handler)
    assert not replies and failures
    assert target.read_bytes()==before
    assert sorted(p.name for p in tmp_path.iterdir())==[config.ONBOARDING_FILE]


def test_onboarding_done_and_reset_roundtrip(tmp_path):
    handler,replies,failures=fixture_handler(tmp_path)
    api.Handler._onboarding_done(handler)
    assert config.onboarding_done(tmp_path)
    api.Handler._onboarding_reset(handler)
    api.Handler._onboarding_reset(handler)  # Already absent also succeeds.
    assert not config.onboarding_done(tmp_path)
    assert not failures
    assert replies==[{"done":True},{"done":False},{"done":False}]
