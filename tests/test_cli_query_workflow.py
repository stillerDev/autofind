"""CLI result actions follow the same alias expansion as search, without real OS actions."""
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.cli import (
    _cmd_alias,
    _cmd_export,
    _cmd_note,
    _cmd_open_top,
    _cmd_pin,
    _cmd_tag,
    _results_markdown,
    _top_hit,
)
from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.indexer import run_index
from core.store import Store


def _fixture(tmp_path):
    root = tmp_path / "corpus"
    root.mkdir()
    path = root / "notes.txt"
    path.write_text("Quarterly budget review with searchable ordinary words and details", encoding="utf-8")
    config = IndexConfig(home=tmp_path / "home")
    db = tmp_path / "index.db"
    embedder = HashingEmbedder()
    store = Store(db, embedder.name, embedder.dim)
    try:
        run_index([root], config, store, embedder)
        store.set_alias("xyzalias", "budget")
        store.commit()
    finally:
        store.close()
    return config, db, embedder, path


def test_export_resolves_alias(tmp_path):
    config, db, _, path = _fixture(tmp_path)
    out = tmp_path / "out.json"
    assert _cmd_export(SimpleNamespace(query="xyzalias", limit=10, format="json", out=out), config, db) == 0
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert [row["path"] for row in payload["hits"]] == [str(path)]


def test_share_and_top_resolution_follow_alias(tmp_path):
    config, db, embedder, path = _fixture(tmp_path)
    store = Store(db, embedder.name, embedder.dim, readonly=True, vector_backend=config.vector_backend)
    try:
        assert str(path) in _results_markdown(store, embedder, "xyzalias", 10)
        hit = _top_hit(store, embedder, "xyzalias")
        assert hit is not None
        assert hit.path == str(path)
    finally:
        store.close()


def test_export_write_error_reports_nonzero_exit(tmp_path, capsys):
    config, db, _, _ = _fixture(tmp_path)
    blocked = tmp_path / "output-directory"
    blocked.mkdir()
    assert _cmd_export(SimpleNamespace(query="budget", limit=10, format="json", out=blocked), config, db) != 0
    output = capsys.readouterr()
    assert "cannot write export" in output.err
    assert "exported" not in output.out


def test_open_top_reports_os_failure_without_false_success(tmp_path, capsys):
    config, db, _, _ = _fixture(tmp_path)
    with patch("core.cli.os.startfile", side_effect=OSError("file unavailable"), create=True):
        assert _cmd_open_top(SimpleNamespace(query="budget"), config, db) != 0
    assert "cannot open" in capsys.readouterr().err


def test_empty_cli_tag_is_not_reported_as_success(tmp_path, capsys):
    config, db, _, path = _fixture(tmp_path)
    assert _cmd_tag(SimpleNamespace(target=str(path), tag="  \t ", off=False), config, db) != 0
    output = capsys.readouterr()
    assert "tag required" in output.err
    assert "tagged" not in output.out


def test_cli_tag_reports_the_normalized_saved_value(tmp_path, capsys):
    config, db, embedder, path = _fixture(tmp_path)
    assert _cmd_tag(SimpleNamespace(target=str(path), tag="  Quarterly   review  ", off=False),
                    config, db) == 0
    assert capsys.readouterr().out.strip() == "tagged: Quarterly review"
    store = Store(db, embedder.name, embedder.dim, readonly=True)
    try:
        assert store.all_tags() == [{"tag": "Quarterly review", "count": 1}]
    finally:
        store.close()


def test_explicit_alias_with_empty_expansion_is_an_error_not_listing(tmp_path, capsys):
    config, db, _, _ = _fixture(tmp_path)
    for expand in (None, ""):
        assert _cmd_alias(SimpleNamespace(alias="budget", expand=expand, drop=None, json=True),
                          config, db) != 0
        output = capsys.readouterr()
        assert "alias and expansion are both required" in output.err
        assert not output.out
    # Omitting both remains the list command.
    assert _cmd_alias(SimpleNamespace(alias=None, expand=None, drop=None, json=True),
                      config, db) == 0
    assert json.loads(capsys.readouterr().out) == {"xyzalias": "budget"}


def test_successful_cli_open_counts_in_usage_and_top_files(tmp_path):
    from core import finders
    config, db, embedder, path = _fixture(tmp_path)
    with patch("core.cli.os.startfile", create=True) as launch:
        for _ in range(2):
            assert _cmd_open_top(SimpleNamespace(query="budget"), config, db) == 0
        assert launch.call_count == 2
        launch.assert_called_with(str(path))
    store = Store(db, embedder.name, embedder.dim, readonly=True)
    try:
        assert [(row.path, row.score) for row in finders.most_opened(store.conn)] == [(str(path), 2)]
    finally:
        store.close()


def test_failed_cli_open_does_not_increment_usage(tmp_path):
    config, db, embedder, _ = _fixture(tmp_path)
    with patch("core.cli.os.startfile", side_effect=OSError("file unavailable"), create=True):
        assert _cmd_open_top(SimpleNamespace(query="budget"), config, db) == 1
    store = Store(db, embedder.name, embedder.dim, readonly=True)
    try:
        assert store.usage_map() == {}
    finally:
        store.close()


def test_successful_cli_open_is_not_failed_by_unavailable_usage_writer(tmp_path, capsys):
    import sqlite3
    config, db, _, path = _fixture(tmp_path)
    with patch("core.cli.os.startfile", create=True) as launch, \
            patch.object(Store, "record_open", side_effect=sqlite3.OperationalError("locked")) as write:
        assert _cmd_open_top(SimpleNamespace(query="budget"), config, db) == 0
    launch.assert_called_once_with(str(path))
    write.assert_called_once()
    assert capsys.readouterr().out.strip() == str(path)

@pytest.mark.parametrize("command", [_cmd_pin, _cmd_tag, _cmd_note])
@pytest.mark.parametrize("target", ["\u00b2", "999999999999999999999"])
def test_invalid_numeric_file_target_is_a_normal_missing_file(command, target, tmp_path, capsys):
    config, db, _, _ = _fixture(tmp_path)
    args = SimpleNamespace(target=target, tag="fixture", text=["fixture"], off=False, json=True)
    assert command(args, config, db) == 1
    assert "not in the index:" in capsys.readouterr().err


def test_cli_personal_actions_keep_valid_id_and_path_resolution(tmp_path):
    config, db, embedder, path = _fixture(tmp_path)
    with Store(db, embedder.name, embedder.dim, readonly=True) as store:
        file_id = store.resolve_paths([str(path)])[str(path)]
    assert _cmd_pin(SimpleNamespace(target=str(file_id), off=False, json=True), config, db) == 0
    assert _cmd_tag(SimpleNamespace(target=str(path), tag="fixture", off=False), config, db) == 0
    assert _cmd_note(SimpleNamespace(target=str(file_id), text=["fixture"], off=False), config, db) == 0
    with Store(db, embedder.name, embedder.dim, readonly=True) as store:
        assert file_id in store.pinned_ids()
        assert store.tags_for([file_id]) == {file_id: ["fixture"]}
        assert store.notes_for([file_id]) == {file_id: "fixture"}


def test_pin_top_does_not_pin_reused_id_from_stale_search(tmp_path, capsys):
    from core import cli

    config, db, embedder, old_path = _fixture(tmp_path)
    replacement = old_path.with_name("replacement.txt")
    real_open = cli._open_store

    def replace_before_write(config, db_path, readonly=True):
        assert not readonly
        with Store(db_path, embedder.name, embedder.dim) as store:
            old_id = int(store.get_file(str(old_path))["id"])
            store.drop_file(old_id)
            store.commit()
            new_id = store.upsert_file(str(replacement), 1, 1, "replacement", "text")
            store.commit()
            assert new_id == old_id  # SQLite reuses the last rowid.
        return real_open(config, db_path, readonly=readonly)

    with patch.object(cli, "_open_store", side_effect=replace_before_write):
        result = cli._cmd_pin_top(SimpleNamespace(query="budget"), config, db)
    with Store(db, embedder.name, embedder.dim, readonly=True) as store:
        assert not store.pinned_ids(), "stale hit pinned the unrelated replacement"
    assert result == 1
    output = capsys.readouterr()
    assert "pinned " not in output.out
    assert "index changed" in output.err


def test_pin_top_unchanged_hit_is_pinned(tmp_path, capsys):
    from core import cli

    config, db, embedder, path = _fixture(tmp_path)
    assert cli._cmd_pin_top(SimpleNamespace(query="budget"), config, db) == 0
    with Store(db, embedder.name, embedder.dim, readonly=True) as store:
        assert store.pinned_ids() == {int(store.get_file(str(path))["id"])}
    assert str(path) in capsys.readouterr().out
