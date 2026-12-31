"""Regression tests for measured performance hot spots.

Every test here pins a behaviour that the fast path must preserve. The
measurements that motivated them live in local-reports/CODE_QUALITY_AUDIT.md.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from core import config as config_mod
from core import group as group_mod
from core import importers as importers_mod
from core import privacy as privacy_mod
from core import query as query_mod
from core import scanner as scanner_mod
from core import search as search_mod
from core import store as store_mod


class ImportRulesTests(unittest.TestCase):
    def test_everything_ini_yields_roots_and_exclusions(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "Everything.ini"
            cfg.write_text(
                "home_path=D:\\\n"
                "folders=D:\\Work;D:\\Docs\n"
                "exclusion_folders=E:\\Recycle\n"
                "exclusions=*.tmp;~$*\n",
                encoding="utf-8",
            )
            rules = importers_mod.read_rules("everything", cfg)
        self.assertEqual(rules.roots, ["D:\\Work", "D:\\Docs"])
        self.assertEqual(rules.exclusions, ["E:\\Recycle", "*.tmp", "~$*"])

    def test_recoll_conf_yields_topdirs_and_skips(self):
        with tempfile.TemporaryDirectory() as tmp:
            conf = Path(tmp) / "recoll.conf"
            conf.write_text(
                "topdirs = /home/me/docs /data\n"
                "skippedPaths = (//myowncache/) \\\n  (/build/)\n"
                "skippedNames = *~ .cache\n",
                encoding="utf-8",
            )
            rules = importers_mod.read_rules("recoll", conf)
        self.assertEqual(rules.roots, ["/home/me/docs", "/data"])
        self.assertEqual(rules.exclusions, ["//myowncache/", "/build/", "*~", ".cache"])

    def test_generic_config_extracts_paths(self):
        # AnyTXT / TextSeek / Copernic have no documented interchange format,
        # so the generic reader pulls absolute paths out of any INI or JSON.
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "anytxt.json"
            cfg.write_text(
                '{"watch_dirs": ["C:\\\\Users\\\\me\\\\Docs", "D:\\\\Books"],'
                ' "cache": "C:\\\\Users\\\\me\\\\AppData\\\\Local\\\\AnyTXT"}',
                encoding="utf-8",
            )
            rules = importers_mod.read_rules("auto", cfg)
        self.assertIn("C:\\Users\\me\\Docs", rules.roots)
        self.assertIn("D:\\Books", rules.roots)
        self.assertNotIn("C:\\Users\\me\\AppData\\Local\\AnyTXT", rules.roots,
                         "a cache directory is not an indexing root")

    def test_apply_rules_merges_without_losing_existing(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            config_mod.save_index_rules(home, {"roots": {"D:\\Keep": {"enabled": True}},
                                               "exclusions": ["*.log"]})
            rules = importers_mod.ImportedRules(
                source="recoll", roots=["/home/me/docs"], exclusions=["/build/"]
            )
            importers_mod.apply_rules(home, rules)
            merged = config_mod.read_index_rules(home)
        self.assertEqual(merged["exclusions"], ["*.log", "/build/"])
        self.assertIn("D:\\Keep", merged["roots"])


class GroupingWindowTests(unittest.TestCase):
    def test_small_result_sets_are_unchanged(self):
        self.assertEqual(search_mod._grouping_window(0, 12, 30), 30)

    def test_large_lists_group_the_same_prefix_on_every_page(self):
        self.assertEqual(search_mod._grouping_window(0, 12, 52_000), 512)
        self.assertEqual(search_mod._grouping_window(900, 12, 52_000), 512)
        self.assertLess(search_mod._grouping_window(0, 12, 52_000), 52_000)


class PredicateTests(unittest.TestCase):
    def test_kind_only_filter_does_not_lower_the_path(self):
        # A full-corpus listing calls matches() 52k times. The path was
        # lowercased unconditionally even when no path-based filter existed.
        class Path(str):
            def lower(self):
                raise AssertionError("path lowercased for a kind-only filter")

        parsed = query_mod.ParsedQuery(kinds={"image"})
        self.assertTrue(parsed.matches(Path("C:\\Pics\\one.jpg"), "image", 1, 0.0))
        self.assertFalse(parsed.matches(Path("C:\\Pics\\one.jpg"), "code", 1, 0.0))

    def test_path_filters_still_work(self):
        parsed = query_mod.parse("ext:py")
        self.assertTrue(parsed.matches("C:\\src\\main.PY", "code", 1, 0.0))
        self.assertFalse(parsed.matches("C:\\docs\\main.md", "text", 1, 0.0))


class Sha256BatchTests(unittest.TestCase):
    def test_large_batches_reduce_sql_round_trips(self):
        # A 52k-row listing issued 106 separate SELECTs of 500 ids each
        # (164 ms). SQLite accepts far more parameters than that.
        conn = Mock()
        conn.execute.return_value.fetchall.return_value = []
        store = Mock()
        store.conn = conn
        store_mod.Store.sha256_for(store, range(10_002))
        self.assertEqual(conn.execute.call_count, 3)
        self.assertEqual(
            [len(call.args[1]) for call in conn.execute.call_args_list],
            [5000, 5000, 2],
        )


class VersionKeyTests(unittest.TestCase):
    NAMES = [
        "report.docx", "report_v2.docx", "final_v2 (1).docx",
        "Report_2024-03-01.pdf", "IMGPIC (2).jpg", "копия抜き.txt",
        "my.file.name.tar.gz", "договор версия 3.pdf", "draft--notes.md",
        "notes.txt", "notes.txt", "plan (1) (2).xlsx", "a.b.c.d",
    ]

    def test_fast_normalisation_matches_the_regex_reference(self):
        def reference(name):
            base = name.rsplit("\\", 1)[-1].rsplit("/", 1)[-1]
            base = base.rsplit(".", 1)[0] if "." in base else base
            base = base.strip().lower()
            cleaned = base
            for _ in range(3):
                stripped = group_mod._VERSION_SUFFIXES.sub("", cleaned).strip()
                if stripped == cleaned:
                    break
                cleaned = stripped
            cleaned = group_mod._GENERIC.sub(" ", cleaned)
            return " ".join(__import__("re").sub(r"[\s._-]+", " ", cleaned).strip().split()) or base

        for name in self.NAMES:
            with self.subTest(name=name):
                self.assertEqual(group_mod.version_key(name), reference(name))

    def test_repeated_names_are_not_recompiled(self):
        # A 52k-row listing used 158,572 regex substitutions just to group the
        # visible 12 rows. Names repeat heavily (36k distinct among 52k).
        with patch.object(group_mod, "stem", wraps=group_mod.stem) as stem:
            for _ in range(3):
                for name in self.NAMES:
                    group_mod.version_key(name)
        self.assertLess(stem.call_count, len(self.NAMES) * 3)


class PrivacyMatchTests(unittest.TestCase):
    def test_reasons_are_unchanged(self):
        cases = [
            ("/home/me/.ssh/id_ed25519", "directory '.ssh'"),
            ("/home/me/vault.kdbx", "filename matches '*.kdbx'"),
            ("/srv/app/.env", "filename matches '*.env'"),
            ("/home/me/wallets/electrum.dat", "directory 'wallets'"),
            ("/home/me/PASSWORDS.txt", "filename matches '*password*'"),
            ("/opt/blender/python/lib/secrets.py", None),
            ("/home/me/project/notes.md", None),
        ]
        for path, expected in cases:
            with self.subTest(path=path):
                self.assertEqual(privacy_mod.match_reason(path), expected)

    def test_no_regex_per_file_pattern(self):
        # fnmatch compiles and runs a regex for every pattern of every file.
        # All shipped patterns are plain globs so a substring/prefix/suffix
        # check is exact and far cheaper on a 52k-row scan.
        with patch.object(privacy_mod.fnmatch, "fnmatch",
                          side_effect=AssertionError("fnmatch was called")):
            self.assertEqual(
                privacy_mod.match_reason("/srv/app/MyPassword.txt"),
                "filename matches '*password*'",
            )
            self.assertIsNone(privacy_mod.match_reason("/srv/app/notes.md"))

    def test_category_state_is_built_once(self):
        active = frozenset({"keys", "secrets"})
        with patch.object(privacy_mod, "_enabled",
                          wraps=privacy_mod._enabled) as build:
            for path in ("/a/id_rsa", "/b/.env", "/c/notes.txt"):
                privacy_mod.match_reason(path, active)
        self.assertEqual(build.call_count, 1, "cache hit on the compiled state")


class IndexedSensitiveTests(unittest.TestCase):
    def test_rows_are_streamed_not_materialised(self):
        # `.fetchall()` built a 52k-row Python list before checking the first
        # one; /api/privacy and /api/audit each paid for it on every request.
        class Row(dict):
            pass

        class Cursor:
            def __iter__(self):
                return iter([Row(id=1, path="/home/me/.ssh/config")])

            def fetchall(self):
                raise AssertionError("fetchall was called")

        cursor = Cursor()
        store = Mock()
        store.conn.execute.return_value = cursor
        found = privacy_mod.indexed_sensitive(store, limit=1)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["file_id"], 1)


class ReclassifyTests(unittest.TestCase):
    def test_unknown_extension_rows_are_not_opened(self):
        # reclassify_kinds read 4 KiB from 20,901 files on every boot (11.5 s
        # of open() alone). Content sniffing already happened when the file was
        # indexed; only deterministic extension rules can change here.
        conn = Mock()
        conn.execute.return_value.fetchone.return_value = None  # missing name revision
        conn.execute.return_value.fetchall.side_effect = [[
            (1, "C:\\docs\\notes.zzunknown", "other"),
            (2, "C:\\src\\main.rs", "other"),
        ], []]
        with patch.object(store_mod.sqlite3, "connect", return_value=conn), \
                patch.object(scanner_mod, "_is_probably_text",
                             side_effect=AssertionError("opened a file")):
            changed = store_mod.reclassify_kinds(Path("C:\\tmp\\index.db"))
        self.assertEqual(changed, 1)
        conn.executemany.assert_called_once_with(
            "UPDATE file_rows SET kind = ? WHERE id = ?", [("code", 2)]
        )

    def test_current_extension_rules_are_applied(self):
        conn = Mock()
        conn.execute.return_value.fetchone.return_value = None  # missing name revision
        conn.execute.return_value.fetchall.side_effect = [[
            (1, "C:\\docs\\notes.md", "other"),
            (2, "C:\\docs\\main.py", "code"),
        ], []]
        with patch.object(store_mod.sqlite3, "connect", return_value=conn):
            changed = store_mod.reclassify_kinds(Path("C:\\tmp\\index.db"))
        self.assertEqual(changed, 1)
        conn.executemany.assert_called_once_with(
            "UPDATE file_rows SET kind = ? WHERE id = ?", [("text", 1)]
        )


if __name__ == "__main__":
    unittest.main()
