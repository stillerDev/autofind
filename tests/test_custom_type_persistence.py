from pathlib import Path
from types import SimpleNamespace

import pytest

from core import api, custom_types


def fixture_handler(home):
    replies, failures = [], []
    handler = SimpleNamespace(
        config=SimpleNamespace(home=home),
        _json=replies.append,
        _error=lambda message,status=400:failures.append((message,status)),
    )
    return handler,replies,failures


def test_long_duplicate_custom_type_ids_stay_valid_after_rename():
    name = "x" * 40
    catalog = custom_types.coerce_types([{"name":name,"masks":["png"]},{"name":name,"masks":["jpg"]}])
    ids = [row.id for row in catalog]
    assert len(set(ids)) == 2
    assert all(len(value)<=32 for value in ids)
    rows = [row.as_dict() for row in catalog]
    rows[1]["name"] = "Renamed"
    assert [row.id for row in custom_types.coerce_types(rows)] == ids


def test_failed_catalog_write_is_not_reported_as_success(tmp_path):
    home = tmp_path / "not-a-directory"
    home.write_text("fixture",encoding="utf-8")
    handler,replies,failures=fixture_handler(home)
    api.Handler._set_types(handler,{"types":[{"name":"Fixture","masks":["png"]}]})
    assert not replies
    assert failures and failures[0][1] == 500


def test_catalog_replace_failure_preserves_previous_file(tmp_path,monkeypatch):
    prior=custom_types.coerce_types([{"name":"Old","masks":["png"]}])
    custom_types.save_types(tmp_path,prior)
    target=tmp_path/custom_types.TYPES_FILE
    before=target.read_bytes()
    actual_replace=Path.replace
    def blocked(source,destination):
        if destination==target:
            raise OSError("fixture: replace failed")
        return actual_replace(source,destination)
    monkeypatch.setattr(Path,"replace",blocked)
    newer=custom_types.coerce_types([{"name":"New","masks":["jpg"]}])
    with pytest.raises(OSError,match="replace failed"):
        custom_types.save_types(tmp_path,newer)
    assert target.read_bytes()==before
    assert sorted(p.name for p in tmp_path.iterdir())==[custom_types.TYPES_FILE]


def test_damaged_catalog_is_not_presented_to_editor_as_empty(tmp_path):
    target=tmp_path/custom_types.TYPES_FILE
    target.write_text("{truncated",encoding="utf-8")
    handler,replies,failures=fixture_handler(tmp_path)
    api.Handler._types(handler)
    assert not replies
    assert failures and failures[0][1]==500
    # The existing lenient reader used by searches still has its documented
    # fallback; the editor is explicitly told not to overwrite unknown data.
    assert custom_types.read_types(tmp_path)==[]


def test_new_catalog_and_successful_api_roundtrip(tmp_path):
    handler,replies,failures=fixture_handler(tmp_path)
    api.Handler._types(handler)
    assert replies==[{"types":[]}]
    api.Handler._set_types(handler,{"types":[{"name":"Fixture","masks":["PNG"]}]})
    api.Handler._types(handler)
    assert not failures
    assert replies[-1]==replies[-2]=={"types":[{"id":"fixture","name":"Fixture","masks":["*.png"]}]}
    assert sorted(p.name for p in tmp_path.iterdir())==[custom_types.TYPES_FILE]
