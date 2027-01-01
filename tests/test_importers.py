"""Seed imports: Everything EFU and Listary text lists become indexed names."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.importers import (
    Entry,
    detect_format,
    filetime_to_unix,
    read_efu,
    read_list,
    read_listary,
    seed_index,
)
from core.indexer import run_index
from core.store import Store

EFU = (
    "Filename,Size,Date Modified,Date Created,Attributes\n"
    "C:\\work\\report.docx,15234,133012345670000000,133012345670000000,32\n"
    "C:\\work\\shot.png,88123,133000000000000000,133000000000000000,32\n"
    "broken,row\n"
    "C:\\work\\plan.txt,100,not-a-date,0,0\n"
)

LISTARY = "\n".join([
    '"C:\\Users\\me\\notes.md"',
    "C:\\Users\\me\\cv.pdf",
    "not a path at all",
    "",
    "D:\\data\\данные.xlsx",
])


class EfuTests(unittest.TestCase):
    def test_filetime_becomes_unix_time(self):
        # the FILETIME epoch itself: 1601-01-01 must map to Unix 0
        # (11 644 473 600 s x 10^7 ticks = 116 444 736 000 000 000)
        self.assertAlmostEqual(filetime_to_unix(116_444_736_000_000_000), 0.0, delta=1e-6)

    def test_efu_rows_and_bad_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "export.efu"
            path.write_text(EFU, encoding="utf-8-sig")
            self.assertEqual(detect_format(path), "efu")
            entries = read_efu(path)
            self.assertEqual(len(entries), 4)  # the broken row is skipped
            by_name = {Path(e.path).name: e for e in entries}
            self.assertEqual(by_name["report.docx"].size, 15234)
            self.assertGreater(by_name["report.docx"].mtime, 1_000_000_000)
            self.assertEqual(by_name["plan.txt"].mtime, 0.0)  # bad date tolerated


class ListaryTests(unittest.TestCase):
    def test_lines_that_look_like_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "listary.txt"
            path.write_text(LISTARY, encoding="utf-8")
            self.assertEqual(detect_format(path), "listary")
            entries = read_listary(path)
            names = {Path(e.path).name for e in entries}
            self.assertEqual(names, {"notes.md", "cv.pdf", "данные.xlsx"})

    def test_autodetect_picks_the_reader(self):
        with tempfile.TemporaryDirectory() as tmp:
            efu = Path(tmp) / "a.efu"
            efu.write_text(EFU, encoding="utf-8")
            txt = Path(tmp) / "b.txt"
            txt.write_text(LISTARY, encoding="utf-8")
            self.assertEqual(len(read_list(efu)), 4)
            self.assertEqual(len(read_list(txt)), 3)


class SeedTests(unittest.TestCase):
    def test_seed_makes_names_searchable_without_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "index.db"
            embedder = HashingEmbedder()
            store = Store(db, embedder.name, embedder.dim)
            entries = [
                Entry(path="C:\\work\\отчёт-2026.docx", size=15234, mtime=1_740_000_000),
                Entry(path="C:\\work\\отчёт-2025.docx", size=14300, mtime=1_700_000_000),
                Entry(path="C:\\work\\фото.png", size=88123, mtime=1_700_000_000),
            ]
            result = seed_index(store, entries)
            self.assertEqual(result["added"], 3)
            # a second pass skips what is already indexed, never downgrading it
            again = seed_index(store, entries)
            self.assertEqual(again["added"], 0)
            self.assertEqual(again["skipped"], 3)
            row = store.get_file("C:\\work\\отчёт-2026.docx")
            self.assertIsNotNone(row)
            self.assertEqual(row["kind"], "docx")
            self.assertEqual(row["sha256"], "")
            store.close()

    def test_seeded_rows_survive_a_real_index_run(self):
        """The seed is a placeholder; the next normal run keeps and enriches."""
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "index.db"
            root = Path(tmp) / "corpus"
            root.mkdir()
            (root / "report.docx").write_bytes(b"stub")  # replaced below
            embedder = HashingEmbedder()
            store = Store(db, embedder.name, embedder.dim)
            seed_index(store, [Entry(path=str(root / "report.docx"),
                                     size=4, mtime=root.joinpath("report.docx").stat().st_mtime)])
            store.close()
            from tests.test_core import make_docx
            make_docx(root / "report.docx", ["Инсталлятор не должен превышать 150 МБ."])
            store = Store(db, embedder.name, embedder.dim)
            try:
                stats = run_index([root], IndexConfig(home=Path(tmp) / "home"),
                                  store, embedder)
                self.assertGreaterEqual(stats.indexed, 1)
                row = store.get_file(str(root / "report.docx"))
                self.assertNotEqual(row["sha256"], "")  # now it has real content
            finally:
                store.close()


def test_listary_bom_preserves_first_exported_path(tmp_path):
    path = tmp_path / "list.txt"
    names = [r"C:\fixture\first.txt", r"C:\fixture\second.txt"]
    path.write_text("\n".join(names), encoding="utf-8-sig")
    with patch("core.importers.Path.stat", side_effect=FileNotFoundError):
        assert [row.path for row in read_list(path)] == names


def test_autodetect_uses_actual_header_not_filename_substrings(tmp_path):
    path = tmp_path / "list.txt"
    names = [r"C:\fixture\Filename notes.txt", r"C:\fixture\Size report.txt"]
    path.write_text("\n".join(names), encoding="utf-8")
    assert detect_format(path) == "listary"
    with patch("core.importers.Path.stat", side_effect=FileNotFoundError):
        assert [row.path for row in read_list(path)] == names


def test_case_variant_efu_header_preserves_size_and_mtime(tmp_path):
    path = tmp_path / "export.efu"
    name = r"C:\fixture\report.txt"
    path.write_text(f"filename,size,date_modified\n{name},17,133012345670000000\n", encoding="utf-8")
    assert detect_format(path) == "efu"
    assert read_list(path) == [Entry(name, 17, filetime_to_unix(133012345670000000))]


def test_file_list_cli_reports_directory_instead_of_traceback(tmp_path, capsys):
    from core.cli import _import_file_list

    directory = tmp_path / "not-a-file"
    directory.mkdir()
    args = SimpleNamespace(path=directory, write=False, json=True)
    assert _import_file_list(args, IndexConfig(home=tmp_path), tmp_path / "index.db") == 2
    output = capsys.readouterr()
    assert "cannot read file list" in output.err
    assert not output.out


def test_file_list_cli_reports_unreadable_csv_encoding(tmp_path, capsys):
    from core.cli import _import_file_list

    path = tmp_path / "invalid.efu"
    path.write_bytes(b"Filename,Size,Date Modified\nC:\\\\fixture\\\\bad-\xff.txt,17,133012345670000000\n")
    args = SimpleNamespace(path=path, write=False, json=True)
    assert _import_file_list(args, IndexConfig(home=tmp_path), tmp_path / "index.db") == 2
    output = capsys.readouterr()
    assert "cannot read file list" in output.err
    assert not output.out


def test_file_list_cli_valid_dry_run_still_returns_json(tmp_path, capsys):
    import json

    from core.cli import _import_file_list

    path = tmp_path / "valid.efu"
    path.write_text(EFU, encoding="utf-8-sig")
    db = tmp_path / "index.db"
    args = SimpleNamespace(path=path, write=False, json=True)
    assert _import_file_list(args, IndexConfig(home=tmp_path), db) == 0
    assert json.loads(capsys.readouterr().out) == {"format": "efu", "entries": 4, "write": False}
    assert not db.exists()


def test_efu_overflowing_filetime_does_not_abort_later_rows(tmp_path):
    path = tmp_path / "large-date.efu"
    invalid = r"C:\fixture\bad-date.txt"
    valid = r"C:\fixture\good-date.txt"
    path.write_text(
        f"Filename,Size,Date Modified\n{invalid},17,{'9' * 400}\n"
        f"{valid},23,133012345670000000\n", encoding="utf-8",
    )
    assert read_efu(path) == [
        Entry(invalid, 17, 0.0),
        Entry(valid, 23, filetime_to_unix(133012345670000000)),
    ]


def test_efu_out_of_range_sizes_do_not_break_index_seed(tmp_path):
    path = tmp_path / "large-size.efu"
    oversized = r"C:\fixture\huge.txt"
    negative = r"C:\fixture\negative.txt"
    valid = r"C:\fixture\good.txt"
    path.write_text(
        f"Filename,Size,Date Modified\n{oversized},9223372036854775808,0\n"
        f"{negative},-1,0\n{valid},23,0\n", encoding="utf-8",
    )
    entries = read_efu(path)
    assert [row.size for row in entries] == [0, 0, 23]
    with Store(tmp_path / "index.db") as store:
        assert seed_index(store, entries) == {"added": 3, "skipped": 0}
        assert store.get_file(valid)["size"] == 23


if __name__ == "__main__":
    unittest.main()
