"""Backend support for the settings/drawer UI: contracts at the HTTP boundary.

Every test uses a throwaway index home and a real loopback server, so Host,
Origin, Content-Type and the response shapes are exercised together — not just
the handler in isolation.
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

import numpy as np

from core import api
from core.config import (
    IndexConfig,
    normalise_patterns,
    portable_status,
    read_index_rules,
    save_index_rules,
    save_privacy_prefs,
)
from core.embed import HashingEmbedder
from core.filevec import to_bits
from core.store import Store


class ConfigRuleTests(unittest.TestCase):
    def test_patterns_validate_and_deduplicate(self):
        self.assertEqual(
            normalise_patterns([" *.tmp ", ".git", "**/node_modules", "*.tmp"]),
            ["*.tmp", ".git", "**/node_modules"],
        )
        # A leading slash is an ignore.py anchor, not an absolute path; drive
        # letters, UNC shares and traversal are the ones to refuse.
        self.assertEqual(normalise_patterns(["/build"]), ["/build"])
        for bad in (["//server/share"], ["C:\\secret"], ["../secret"],
                    ["a\nb"], ["x" * 300], [7]):
            with self.assertRaises(ValueError):
                normalise_patterns(bad)

    def test_rules_round_trip_and_read_is_defensive(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            self.assertEqual(read_index_rules(home), {"roots": {}, "exclusions": []})
            saved = save_index_rules(home, {
                "roots": {str(home / "docs"): {
                    "enabled": False,
                    "excluded_dirs": ["node_modules"],
                    "exclusions": ["*.bak"],
                    "max_file_mb": 12,
                }},
                "exclusions": ["*.tmp", "!keep.tmp"],
            })
            self.assertEqual(saved["exclusions"], ["*.tmp", "!keep.tmp"])
            self.assertEqual(read_index_rules(home), saved)
            (home / "index-rules.json").write_text("{not json", encoding="utf-8")
            self.assertEqual(read_index_rules(home), {"roots": {}, "exclusions": []})

    def test_portable_status_uses_effective_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "bin" / "AutoFind.exe"
            home = Path(tmp) / "bin" / "data"
            with patch.dict("os.environ", {"AUTOFIND_HOME": str(home)}):
                status = portable_status(home, exe)
            self.assertTrue(status["portable"])
            self.assertEqual(status["data_dir"], str(Path(tmp) / "bin" / "data"))
            with patch.dict("os.environ", {}, clear=True):
                self.assertFalse(portable_status(home, exe)["portable"])

    def test_tail_reads_only_the_end_of_a_large_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "autofind.log"
            path.write_text("".join(f"line {index}\n" for index in range(20000)), encoding="utf-8")
            tail = api._tail_lines(path, 5)
            self.assertEqual(len(tail), 5)
            self.assertEqual(tail[-1], "line 19999")
            big = Path(tmp) / "wide.log"
            big.write_bytes(b"x" * (400 * 1024) + b"last line\n")
            tail = api._tail_lines(big, 1)
            self.assertEqual(len(tail), 1)
            self.assertLessEqual(len(tail[0]), api.TAIL_MAX_LINE_CHARS)
            self.assertTrue(tail[0].endswith("last line"))


class HttpFeatureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        base = Path(cls.tmp.name)
        cls.config = IndexConfig(home=base / "home")
        cls.config.ensure_home()
        cls.db = base / "index.db"
        embedder = HashingEmbedder()
        store = Store(cls.db, embedder.name, embedder.dim)
        try:
            store.conn.execute("INSERT INTO dirs(dir_id, path) VALUES(1, 'C:\\corpus')")
            for file_id, name in ((1, "one.txt"), (2, "two.txt")):
                store.conn.execute(
                    "INSERT INTO file_rows(id, dir_id, name, size, mtime, sha256, kind, indexed_at) "
                    "VALUES(?, 1, ?, 10, 1, x'01', 'text', 1)", (file_id, name)
                )
                store.conn.execute(
                    "INSERT INTO file_vectors(file_id, dim, bits) VALUES(?, ?, ?)",
                    (file_id, embedder.dim, to_bits(np.ones(embedder.dim, dtype=np.float32))),
                )
            store.conn.execute(
                "INSERT INTO notes(file_id, text, added_at) VALUES(1, 'remember this', 2.0)"
            )
            store.conn.execute(
                "INSERT INTO aliases(alias, expand) VALUES('cv', 'resume')"
            )
            store.conn.executemany(
                "INSERT INTO recent_searches(q, at) VALUES(?, ?)",
                [("cv", 3.0), ("cv", 4.0), ("report", 5.0)],
            )
            store.conn.execute(
                "INSERT INTO saved(query, label, created, used, last_used) "
                "VALUES('cv', 'CVs', 1.0, 2, 4.0)"
            )
            store.commit()
        finally:
            store.close()
        cls.server, cls.base = api.start_server(cls.db, cls.config, port=0)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        if api.STATE.mcp is not None:
            api.STATE.mcp.close()
            api.STATE.mcp = None
        api.close_write_store()
        api.STATE.read_stores.close_all()
        cls.tmp.cleanup()

    def _request(self, method: str, path: str, payload=None, headers=None):
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        request_headers = {"Content-Type": "application/json"}
        request_headers.update(headers or {})
        request = urllib.request.Request(
            self.base + path.lstrip("/"), data=data,
            headers=request_headers, method=method,
        )
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as caught:
            return caught.code, json.loads(caught.read().decode("utf-8"))

    def test_vault_status_is_read_only_and_secret_free(self):
        status, body = self._request("GET", "/api/vault")
        self.assertEqual(status, 200)
        self.assertIn("mode", body)
        self.assertIn("present", body)
        self.assertIn("sealed", body)
        self.assertNotIn("passphrase", json.dumps(body).lower().replace("passphrase_env", ""))
        status, _ = self._request("POST", "/api/vault", {"passphrase": "short"})
        self.assertEqual(status, 400)

    def test_vault_status_reports_only_passphrase_kdf_header(self):
        key = Path(self.tmp.name) / "vault.key"
        key.write_bytes(api.vault_mod.KEY_MAGIC_V2 + b'{"kdf":"scrypt"} wrapped-secret')
        with (
            patch.object(api.vault_mod, "key_mode", return_value="passphrase"),
            patch.object(api.vault_mod, "key_path", return_value=key),
            patch.object(api.vault_mod, "current", return_value=None),
        ):
            status, body = self._request("GET", "/api/vault/status")
        self.assertEqual(status, 200)
        self.assertEqual(body["kdf"], "scrypt")
        self.assertNotIn("wrapped-secret", json.dumps(body))

    def test_autostart_status_reports_enabled_flag(self):
        status, body = self._request("GET", "/api/autostart")
        self.assertEqual(status, 200)
        self.assertIn("enabled", body)
        self.assertIn("supported", body)

    def test_rules_and_exclusions_validate_at_http_boundary(self):
        status, body = self._request("GET", "/api/rules")
        self.assertEqual(status, 200)
        self.assertEqual(body, {"roots": {}, "exclusions": []})
        rules = {
            "roots": {str(Path(self.tmp.name) / "docs"): {"enabled": True, "exclusions": ["*.bak"]}},
            "exclusions": ["*.tmp"],
        }
        status, body = self._request("POST", "/api/rules", rules)
        self.assertEqual(status, 200)
        status, body = self._request("GET", "/api/exclusions")
        self.assertEqual(body["exclusions"], ["*.tmp"])
        status, _ = self._request("POST", "/api/exclusions", {"exclusions": ["C:\\absolute"]})
        self.assertEqual(status, 400)
        status, body = self._request("GET", "/api/rules")
        self.assertEqual(body["exclusions"], ["*.tmp"], "a rejected write must not persist")

    def test_backup_status_and_backup_to_requested_directory(self):
        status, body = self._request("GET", "/api/backup")
        self.assertEqual(status, 200)
        self.assertTrue(body["exists"])
        destination = Path(self.tmp.name) / "backups"
        status, body = self._request("POST", "/api/backup", {"to": str(destination)})
        self.assertEqual(status, 200)
        archive = Path(body["archive"])
        self.assertTrue(archive.is_file())
        self.assertGreater(archive.stat().st_size, 0)
        status, body = self._request("GET", "/api/backup")
        self.assertEqual(body["last"]["archive"], str(archive))
        self.assertTrue(any(item["name"] == archive.name for item in body["archives"]))
        status, _ = self._request("POST", "/api/backup", {"to": "relative/path"})
        self.assertEqual(status, 400)

    def test_backup_rejects_file_destination(self):
        status, body = self._request("POST", "/api/backup", {"destination": str(self.db)})
        self.assertEqual(status, 400)
        self.assertEqual(body, {"error": "destination is not a directory"})

    def test_backup_browser_gate_rejects_writes_before_creating_destination(self):
        destination = Path(self.tmp.name) / "blocked-backups"
        for headers in (
            {"Origin": self.base.rstrip("/")},
            {"Origin": self.base.rstrip("/"), "Sec-Fetch-Site": "cross-site",
             "X-AutoFind-Token": api.STATE.session_token},
        ):
            with self.subTest(headers=list(headers)):
                status, _ = self._request("POST", "/api/backup", {"to": str(destination)}, headers)
                self.assertEqual(status, 403)
                self.assertFalse(destination.exists())

    def test_portable_and_audit_categories(self):
        status, body = self._request("GET", "/api/portable")
        self.assertEqual(status, 200)
        self.assertIn("portable", body)
        status, body = self._request("GET", "/api/audit")
        self.assertEqual(status, 200)
        self.assertIn("categories", body["sensitive"])

    def test_similar_files_uses_stored_vectors(self):
        status, body = self._request("GET", "/api/similar-files?id=1&limit=5")
        self.assertEqual(status, 200)
        self.assertEqual(len(body["files"]), 1)
        self.assertEqual(body["files"][0]["file_id"], 2)
        self.assertGreater(body["files"][0]["score"], 0)

    def test_notes_crud_and_history_joins_usage(self):
        status, body = self._request("GET", "/api/notes")
        self.assertEqual(status, 200)
        self.assertEqual(body["notes"][0]["text"], "remember this")
        status, body = self._request("GET", "/api/notes?ids=1")
        self.assertEqual(body["notes"], {"1": "remember this"})
        status, body = self._request("GET", "/api/history?limit=10")
        self.assertEqual(status, 200)
        cv = next(item for item in body["history"] if item["query"] == "cv")
        self.assertTrue(cv["saved"])
        self.assertEqual(cv["uses"], 4)  # 2 recent repeats + 2 saved uses
        status, _ = self._request("POST", "/api/note", {"id": 1, "text": "updated note"})
        self.assertEqual(status, 200)
        status, _ = self._request("POST", "/api/note/drop", {"id": 1})
        self.assertEqual(status, 200)
        status, body = self._request("GET", "/api/notes")
        self.assertEqual(body["notes"], [])

    def test_tag_color_route_round_trip(self):
        status, body = self._request(
            "POST", "/api/tag-color", {"tag": "  project   alpha ", "color": "#336699"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(body, {"tag": "project alpha", "color": "#336699", "ok": True})
        status, body = self._request("GET", "/api/tag-colors")
        self.assertEqual(status, 200)
        self.assertEqual(body, {"colors": {"project alpha": "#336699"}})
        status, _ = self._request(
            "POST", "/api/tag-color", {"tag": "project alpha", "color": None},
        )
        self.assertEqual(status, 200)
        self.assertEqual(self._request("GET", "/api/tag-colors")[1], {"colors": {}})

    def test_privacy_categories_strict_validation(self):
        status, body = self._request("GET", "/api/privacy/categories")
        self.assertEqual(status, 200)
        self.assertIn("keys", body["available"])
        self.assertTrue(all(item["enabled"] for item in body["categories"]))
        status, _ = self._request("POST", "/api/privacy/categories",
                                  {"categories": ["keys", "not-a-category"]})
        self.assertEqual(status, 400)
        status, body = self._request("POST", "/api/privacy/categories",
                                     {"categories": ["keys"]})
        self.assertEqual(status, 200)
        enabled = [item["id"] for item in body["categories"] if item["enabled"]]
        self.assertEqual(enabled, ["keys"])
        # Restore the default so other tests do not inherit a narrowed guard.
        self._request("POST", "/api/privacy/categories",
                      {"categories": body["available"]})

    def test_privacy_settings_filter_unknown_categories(self):
        was_enabled = self.config.privacy
        old_categories = self.config.privacy_categories
        try:
            status, body = self._request(
                "POST", "/api/privacy", {"enabled": False, "categories": ["keys", "unknown"]},
            )
            self.assertEqual(status, 200)
            self.assertFalse(body["enabled"])
            self.assertEqual(
                [item["id"] for item in body["categories"] if item["enabled"]],
                ["keys"],
            )
        finally:
            self.config.privacy = was_enabled
            self.config.privacy_categories = old_categories
            save_privacy_prefs(self.config)

    def test_privacy_purge_uses_active_categories(self):
        expected = {"removed": 0, "files": []}
        with patch("core.privacy.purge_indexed", return_value=expected) as purge:
            status, body = self._request("POST", "/api/privacy/purge", {})
        self.assertEqual(status, 200)
        self.assertEqual(body, expected)
        self.assertEqual(purge.call_args.kwargs["categories"], self.config.privacy_categories)

    def test_privacy_purge_service_closes_store_on_success_and_failure(self):
        from core.privacy_service import purge

        class FakeStore:
            closed = False

            def close(self):
                self.closed = True

        for raises in (False, True):
            with self.subTest(raises=raises):
                store = FakeStore()
                side_effect = RuntimeError("purge failed") if raises else None
                with patch(
                    "core.privacy.purge_indexed",
                    return_value={"removed": 0, "files": []},
                    side_effect=side_effect,
                ):
                    if raises:
                        with self.assertRaisesRegex(RuntimeError, "purge failed"):
                            purge(lambda store=store: store, self.config.privacy_categories)
                    else:
                        self.assertEqual(
                            purge(lambda store=store: store, self.config.privacy_categories),
                            {"removed": 0, "files": []},
                        )
                self.assertTrue(store.closed)

    def test_translation_indicator_reflects_personal_rewrites(self):
        status, body = self._request("GET", "/api/search?q=cv")
        self.assertEqual(status, 200)
        self.assertEqual(set(body), {
            "query", "ms", "total", "approx", "offset", "next_offset", "sort",
            "mode", "chips", "hints", "suggestion", "translated", "translation",
            "facets", "groups", "collapsed", "hits", "images",
        })
        self.assertTrue(body["translated"])
        self.assertEqual(body["translation"]["by"], "personal")
        self.assertEqual(body["translation"]["original"], "cv")
        self.assertEqual(body["translation"]["rewritten"], "resume")

    def test_index_route_preserves_root_rules_and_job_response(self):
        root = str(Path(self.tmp.name) / "indexed")
        extra = str(Path(self.tmp.name) / "excluded")
        rules = {"roots": {root: {"enabled": True, "excluded_dirs": [extra]}}}
        with patch.object(__import__("core.indexing_service", fromlist=["rules_for_roots"]), "rules_for_roots", return_value={root: rules["roots"][root]}), \
             patch.object(api.STATE.job, "job_id", "1" * 32), \
             patch.object(api.STATE.job, "start", return_value=True) as start:
            status, body = self._request("POST", "/api/index", {"roots": [root], "prune": True})
        self.assertEqual(status, 202)
        self.assertEqual(body, {"started": True, "roots": [root], "job_id": "1" * 32})
        args = start.call_args.args
        self.assertEqual(args[0], [root])
        self.assertEqual(args[1].excluded_dirs, self.config.excluded_dirs | {extra})
        self.assertEqual(args[2], self.db)
        self.assertTrue(args[3])

    def test_index_route_rejects_empty_and_disabled_roots(self):
        status, body = self._request("POST", "/api/index", {"roots": []})
        self.assertEqual(status, 400)
        self.assertEqual(body, {"error": "roots required"})
        root = str(Path(self.tmp.name) / "disabled")
        with patch.object(__import__("core.indexing_service", fromlist=["rules_for_roots"]), "rules_for_roots", return_value={}):
            status, body = self._request("POST", "/api/index", {"roots": [root]})
        self.assertEqual(status, 409)
        self.assertEqual(body, {"error": "all requested roots are disabled by indexing rules"})

    def test_reindex_folder_accepts_plural_paths_and_deduplicates(self):
        root = str(Path(self.tmp.name).resolve())
        with patch.object(api.STATE.job, "start", return_value=True) as start:
            status, body = self._request(
                "POST", "/api/reindex/folder", {"folders": [root, root], "prune": True},
            )
        self.assertEqual(status, 202)
        self.assertEqual(body, {"started": True, "roots": [root]})
        self.assertEqual(start.call_args.args[0], [root])
        self.assertTrue(start.call_args.args[3])

    def test_reindex_folder_rejects_bad_lists_before_starting_job(self):
        too_many = [self.tmp.name] * 51
        for folders, message in (
            ([], "folder or folders required (at most 50)"),
            (too_many, "folder or folders required (at most 50)"),
            ([self.tmp.name, 4], "folders must be non-empty strings"),
            ([str(Path(self.tmp.name) / "missing")], f"not a folder: {Path(self.tmp.name) / 'missing'}"),
        ):
            with self.subTest(folders=folders[:2]), patch.object(api.STATE.job, "start") as start:
                status, body = self._request("POST", "/api/reindex-folder", {"folders": folders})
                self.assertEqual(status, 400)
                self.assertEqual(body, {"error": message})
                start.assert_not_called()

    def test_onboarding_handles_missing_default_folders(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            existing = home / "Downloads"
            existing.mkdir()
            with patch.object(api, "_known_folder_path", return_value=None), \
                 patch.object(api.Path, "home", return_value=home), \
                 patch.object(api.autostart, "status", return_value=False):
                status, body = self._request("GET", "/api/onboarding")
            self.assertEqual(status, 200)
            self.assertEqual(body["roots"], [str(existing.resolve())])
            existing.rmdir()
            with patch.object(api, "_known_folder_path", return_value=None), \
                 patch.object(api.Path, "home", return_value=home), \
                 patch.object(api.autostart, "status", return_value=False):
                status, body = self._request("GET", "/api/onboarding")
            self.assertEqual(status, 200)
            self.assertEqual(body["roots"], [])

    def test_index_rejects_malformed_roots_and_prune_before_job_start(self):
        root = str(Path(self.tmp.name).resolve())
        for payload in (
            {"roots": root}, {"roots": {root: True}}, {"roots": [False]}, {"roots": None},
            {"roots": [" "]}, {"roots": [root, 123]},
            {"roots": [root], "prune": "false"},
        ):
            with self.subTest(payload=payload), patch.object(api.STATE.job, "start", return_value=True) as start:
                status, body = self._request("POST", "/api/index", payload)
                self.assertEqual(status, 400, body)
                start.assert_not_called()

    def test_reindex_folder_rejects_string_prune_before_job_start(self):
        root = str(Path(self.tmp.name).resolve())
        with patch.object(api.STATE.job, "start", return_value=True) as start:
            status, body = self._request("POST", "/api/reindex/folder", {
                "folders": [root], "prune": "false",
            })
            self.assertEqual(status, 400, body)
            start.assert_not_called()

    def test_watch_rejects_malformed_roots_without_starting_or_defaulting(self):
        root = str(Path(self.tmp.name).resolve())
        for raw in (root, {root: True}, False, None, [root, 17], [""]):
            with self.subTest(raw=raw), \
                 patch.object(api, "_default_roots", return_value=[root]) as defaults, \
                 patch("core.watch.Watcher.start") as start:
                status, body = self._request("POST", "/api/watch", {"enabled": True, "roots": raw})
                self.assertEqual(status, 400, body)
                defaults.assert_not_called()
                start.assert_not_called()

    def test_watch_route_keeps_empty_root_and_disable_responses(self):
        with patch.object(api, "_default_roots", return_value=[]):
            status, body = self._request("POST", "/api/watch", {"enabled": True, "roots": []})
        self.assertEqual(status, 400)
        self.assertEqual(body, {"error": "no folders to watch"})
        status, body = self._request("POST", "/api/watch", {"enabled": False})
        self.assertEqual(status, 200)
        self.assertEqual(body, {"running": False, "roots": []})

    def test_full_reindex_uses_indexed_parent_folders(self):
        with patch.object(api.STATE.job, "start", return_value=True) as start:
            status, body = self._request("POST", "/api/reindex", {})
        self.assertEqual(status, 202)
        self.assertEqual(body, {"started": True, "roots": ["C:\\corpus"]})
        self.assertEqual(start.call_args.args[0], ["C:\\corpus"])
        self.assertFalse(start.call_args.args[3])

    def test_reindex_one_preserves_id_validation_and_missing_file_status(self):
        for file_id, expected_status, expected_error in (
            ("invalid", 400, "id required"),
            ("9999", 404, "no such file"),
        ):
            with self.subTest(file_id=file_id):
                status, body = self._request("POST", "/api/reindex-one", {"id": file_id})
                self.assertEqual(status, expected_status)
                self.assertEqual(body, {"error": expected_error})

    def test_image_list_and_missing_thumbnail_keep_response_shapes(self):
        status, body = self._request("GET", "/api/images?limit=999&offset=-5")
        self.assertEqual(status, 200)
        self.assertEqual(body, {"images": []})
        status, body = self._request("GET", "/api/thumb?id=9999")
        self.assertEqual(status, 404)
        self.assertEqual(body, {"error": "no thumbnail"})

    def test_preview_preserves_file_metadata_and_text_fields(self):
        status, body = self._request("GET", "/api/preview?id=1&chars=40")
        self.assertEqual(status, 200)
        self.assertEqual(set(body), {
            "file_id", "path", "name", "kind", "size", "mtime", "opens",
            "exists", "text", "truncated", "image", "preview_reason",
        })
        self.assertEqual(body["file_id"], 1)
        self.assertEqual(body["name"], "one.txt")
        self.assertEqual(body["text"], "")
        self.assertFalse(body["truncated"])
        self.assertIsNone(body["image"])

    def test_similar_images_keeps_empty_response_shape(self):
        with patch.object(api, "get_visual_embedder", return_value=object()), \
             patch("core.search.similar_images", return_value=[]) as similar:
            status, body = self._request("GET", "/api/similar?id=0")
        self.assertEqual(status, 200)
        self.assertEqual(body, {"images": []})
        self.assertEqual(similar.call_args.kwargs, {"limit": 12})

    def test_screenshot_index_rejects_paths_outside_screenshot_directory(self):
        outside = Path(self.tmp.name) / "outside.png"
        outside.write_bytes(b"image")
        status, body = self._request("POST", "/api/screenshot", {"path": str(outside)})
        self.assertEqual(status, 400)
        self.assertEqual(body, {
            "error": "path must be a file inside the screenshots folder",
        })

    def test_reindex_folder_uses_existing_job(self):
        with patch.object(api.STATE.job, "start", return_value=True) as started:
            status, body = self._request(
                "POST", "/api/reindex-folder", {"folder": self.tmp.name}
            )
        self.assertEqual(status, 202)
        self.assertTrue(body["started"])
        args = started.call_args.args
        self.assertEqual(args[0], [self.tmp.name])
        status, _ = self._request("POST", "/api/reindex-folder",
                                  {"folder": str(Path(self.tmp.name) / "missing")})
        self.assertEqual(status, 400)

    def test_system_status_reports_models_privacy_and_index_location(self):
        status, body = self._request("GET", "/api/status")
        self.assertEqual(status, 200)
        self.assertEqual(set(body), {
            "text_embedder", "visual_embedder", "visual_supports_text", "ocr",
            "privacy", "watching", "db", "default_roots", "portable", "version",
        })
        self.assertEqual(body["db"], str(self.db))
        self.assertEqual(body["privacy"]["enabled"], self.config.privacy)
        self.assertIsInstance(body["default_roots"], list)
        self.assertIsInstance(body["watching"], bool)

    def test_kensaku_sqlite_import_quotes_external_table_names(self):
        import sqlite3

        from core.migrate import _read_sqlite

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "kensaku.db"
            connection = sqlite3.connect(path)
            connection.execute('CREATE TABLE "pinned "" files" (path TEXT)')
            connection.execute(
                'INSERT INTO "pinned "" files" VALUES (?)',
                (str(Path(tmp) / "report.txt"),),
            )
            connection.commit()
            connection.close()
            source = _read_sqlite(path)
        self.assertEqual(source.pins, [str(Path(tmp) / "report.txt")])

    def test_kensaku_import_reports_missing_pins_with_a_bounded_list(self):
        from core import migrate

        source = migrate.Source(path=Path(self.tmp.name) / "kensaku.json", kind="json")
        source.pins.extend(str(Path(self.tmp.name) / f"missing-{i}.txt") for i in range(25))
        with patch.object(migrate, "find_sources", return_value=[source]):
            status, scanned = self._request("GET", "/api/import/kensaku")
            self.assertEqual(status, 200)
            self.assertEqual(scanned["pins"], 25)
            status, imported = self._request("POST", "/api/import/kensaku", {})
        self.assertEqual(status, 200)
        self.assertTrue(imported["found"])
        self.assertEqual(imported["pins"], 0)
        self.assertEqual(imported["missing_count"], 25)
        self.assertEqual(imported["missing"], source.pins[:20])

    def test_kensaku_import_returns_empty_report_without_a_source(self):
        from core import migrate

        with patch.object(migrate, "find_sources", return_value=[]):
            status, report = self._request("POST", "/api/import/kensaku", {})
        self.assertEqual(status, 200)
        self.assertEqual(report, {
            "found": False, "pins": 0, "saved": 0, "aliases": 0, "missing": [],
        })

    def test_kensaku_import_checks_origin_and_index_activity_before_discovery(self):
        from core import migrate

        with patch.object(migrate, "find_sources") as discover:
            status, _ = self._request(
                "POST", "/api/import/kensaku", {}, {"Sec-Fetch-Site": "cross-site"},
            )
            self.assertEqual(status, 403)
            with patch.object(api.STATE.job, "running", True):
                status, report = self._request("POST", "/api/import/kensaku", {})
            self.assertEqual(status, 409)
            self.assertEqual(report, {"error": "indexing is running; try again when it finishes"})
            discover.assert_not_called()

    def test_log_and_self_test_viewers_are_bounded_and_live(self):
        status, body = self._request("GET", "/api/log?lines=7")
        self.assertEqual(status, 200)
        self.assertLessEqual(len(body["lines"]), 7)
        status, body = self._request("GET", "/api/self-test")
        self.assertEqual(status, 200)
        self.assertIn("ok", body)

    def test_host_and_content_type_checks_cover_new_routes(self):
        request = urllib.request.Request(
            self.base + "api/rules", headers={"Host": "127.0.0.1:9999"}
        )
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request, timeout=10)
        self.assertEqual(caught.exception.code, 403)
        request = urllib.request.Request(
            self.base + "api/rules", data=b"{}",
            headers={"Content-Type": "text/plain"}, method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request, timeout=10)
        self.assertEqual(caught.exception.code, 415)


if __name__ == "__main__":
    unittest.main()
