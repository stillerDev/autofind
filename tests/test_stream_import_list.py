import argparse
import json

import pytest

from core import cli
from core.config import IndexConfig
from core.importers import iter_list, read_list
from core.store import Store


@pytest.mark.parametrize("fmt, content", [
    ("efu", 'Filename,Size,Date Modified,Date Created,Attributes\n"C:\\Synthetic\\a,b.txt",4,133012345670000000,0,32\n,,bad,0,0\nC:\\Synthetic\\a.txt,3,2025-01-01T00:00:00Z,0,32\nC:\\Synthetic\\b.txt,5,Mon 12 Nov 2024 18:24:00 +0000,0,32\n'),
    ("listary", '\nnot a file\n"C:\\Synthetic\\a.txt"\nC:\\Synthetic\\b.txt\nC:\\Synthetic\\a.txt\n'),
])
def test_streamed_import_reader_exact_and_closes_file(tmp_path, fmt, content):
    source = tmp_path / ("files.efu" if fmt == "efu" else "files.txt")
    source.write_text(content, encoding="utf-8")
    assert list(iter_list(source, fmt)) == read_list(source, fmt)
    iterator = iter_list(source, fmt)
    next(iterator)
    iterator.close()
    source.unlink()


def test_streamed_cli_reports_same_preview_and_never_downgrades_rich_rows(tmp_path, capsys, monkeypatch):
    source = tmp_path / "files.efu"
    source.write_text("Filename,Size,Date Modified,Date Created,Attributes\nC:\\Synthetic\\a.txt,3,0,0,0\nC:\\Synthetic\\b.txt,5,0,0,0\nC:\\Synthetic\\b.txt,9,0,0,0\n", encoding="utf-8")
    config = IndexConfig(home=tmp_path / "home")
    config.home.mkdir()
    monkeypatch.setenv("AUTOFIND_EMBEDDER", "hashing")
    with Store(config.db_path, ram_bm25=False) as store:
        store.upsert_file("C:\\Synthetic\\a.txt", 123, 10.0, "existing-hash", "text")
    args = argparse.Namespace(path=str(source), write=False, json=True)
    reports = []
    for flag in ("0", "1"):
        monkeypatch.setenv("AUTOFIND_STREAM_IMPORT_LIST", flag)
        assert cli._import_file_list(args, config, config.db_path) == 0
        reports.append(json.loads(capsys.readouterr().out))
    assert reports[0] == reports[1] == {"format": "efu", "entries": 3, "write": False}
    args.write = True
    assert cli._import_file_list(args, config, config.db_path) == 0
    assert json.loads(capsys.readouterr().out) == {"added": 1, "skipped": 2, "format": "efu"}
    with Store(config.db_path, readonly=True, ram_bm25=False) as store:
        assert store.get_file("C:\\Synthetic\\a.txt")["size"] == 123
        assert store.get_file("C:\\Synthetic\\a.txt")["sha256"] == "existing-hash"
        assert store.get_file("C:\\Synthetic\\b.txt")["size"] == 5
    source.unlink()


def test_streamed_cli_rolls_back_late_input_failure_and_closes_file(tmp_path, monkeypatch, capsys):
    source = tmp_path / "broken.efu"
    prefix = b"Filename,Size,Date Modified,Date Created,Attributes\n"
    lines = b"".join(f"C:\\Synthetic\\new-{i:05d}.txt,1,0,0,0\n".encode() for i in range(5000))
    source.write_bytes(prefix + lines + b"\xff\xfe\xff\n")
    config = IndexConfig(home=tmp_path / "home")
    config.home.mkdir()
    monkeypatch.setenv("AUTOFIND_EMBEDDER", "hashing")
    with Store(config.db_path, ram_bm25=False) as store:
        store.upsert_file("C:\\Synthetic\\existing.txt", 11, 0, "existing-hash", "text")
    monkeypatch.setenv("AUTOFIND_STREAM_IMPORT_LIST", "1")
    original = Store.upsert_file
    writes = []
    def counted(self, *args, **kwargs):
        writes.append(1)
        return original(self, *args, **kwargs)
    monkeypatch.setattr(Store, "upsert_file", counted)
    args = argparse.Namespace(path=str(source), write=True, json=True)
    assert cli._import_file_list(args, config, config.db_path) == 2
    assert "cannot read file list" in capsys.readouterr().err
    assert len(writes) > 0, "failure must occur after writes have begun"
    with Store(config.db_path, readonly=True, ram_bm25=False) as store:
        rows = store.conn.execute("SELECT path,size,sha256 FROM files").fetchall()
        assert [tuple(row) for row in rows] == [("C:\\Synthetic\\existing.txt", 11, "existing-hash")]
    source.unlink()
