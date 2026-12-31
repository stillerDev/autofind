"""Regression coverage for destructive actions, transport and sealed previews."""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from core import api, image_service, store_sealed, user_data_service, vault
from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.store import Store
from tests.test_api_writes import ApiFixture


class TransportRegressionTests(ApiFixture):
    def test_non_object_api_body_is_client_error(self):
        for body in (b"[]", b"null", b"42", b'"hello"'):
            with self.subTest(body=body):
                status, result = self._request("POST", "/api/tag", body=body)
                self.assertEqual(status, 400)
                self.assertIn("object", result["error"])

    def test_malformed_host_header_is_rejected(self):
        for host in ("[broken", "127.0.0.1:abc"):
            with self.subTest(host=host):
                status, _ = self._request("GET", "/api/health", headers={"Host": host})
                self.assertEqual(status, 403)

    def test_non_ascii_session_token_is_rejected(self):
        status, _ = self._request("GET", "/api/stats?t=%C3%A9",
                                  headers={"Sec-Fetch-Site": "same-origin"})
        self.assertEqual(status, 403)

    def test_non_ascii_mcp_token_is_rejected(self):
        status, _ = self._request("POST", "/mcp", {}, headers={"Authorization": "Bearer \xe9"})
        self.assertEqual(status, 401)

    def test_delete_requires_actual_integer_array(self):
        with mock.patch.object(api, "_trash_path") as trash:
            for ids in ("12", {"1": True}, [True], [1.9], [0], [2**63]):
                with self.subTest(ids=ids):
                    status, _ = self._request("POST", "/api/delete", {"ids": ids})
                    self.assertEqual(status, 400)
            trash.assert_not_called()
        self.assertTrue(all(Path(path).exists() for path in self.paths))

    def test_delete_rejects_directory_replacing_file(self):
        victim = Path(self.paths[2])
        original = victim.read_bytes()
        victim.unlink()
        victim.mkdir()
        nested = victim / "important.txt"
        nested.write_text("do not remove", encoding="utf-8")
        try:
            with mock.patch.object(api, "_trash_path") as trash:
                status, result = self._request("POST", "/api/delete", {"ids": [3]})
                self.assertEqual(status, 200)
                self.assertEqual(result["deleted"], 0)
                self.assertEqual(result["failed"][0]["id"], 3)
                trash.assert_not_called()
            self.assertTrue(nested.is_file())
        finally:
            nested.unlink()
            victim.rmdir()
            victim.write_bytes(original)

    def test_invalid_note_and_color_are_client_errors(self):
        self.assertEqual(self._request("POST", "/api/note", {"id": 0, "text": "x"})[0], 400)
        self.assertEqual(self._request("POST", "/api/note", {"id": 1, "text": []})[0], 400)
        self.assertEqual(self._request("POST", "/api/tag-color", {"tag": "x", "color": "#GGGGGG"})[0], 400)

    def test_screen_reads_and_invalid_posts_do_not_recreate_key(self):
        from core.screen_memory import ScreenMemory

        memory = ScreenMemory(self.home, create=False)
        self._request("POST", "/api/screen", {"action": "erase"})
        self.assertEqual(self._request("GET", "/api/screen?action=search&q=anything"),
                         (200, {"query": "anything", "hits": []}))
        self.assertEqual(self._request("GET", "/api/screen?action=recent"),
                         (200, {"frames": []}))
        self.assertEqual(self._request("POST", "/api/screen", {"action": "bogus"})[0], 400)
        self.assertFalse(memory.key_path.exists())
        self.assertFalse(memory.db_path.exists())

    def test_seal_refuses_while_watcher_running(self):
        watcher = mock.Mock()
        watcher.state.running = True
        with mock.patch.object(api.STATE, "watcher", watcher):
            with mock.patch("core.vault_service.start_seal") as start:
                self.assertEqual(self._request("POST", "/api/seal", {"action": "on"})[0], 409)
                start.assert_not_called()

    def test_index_start_refuses_during_seal(self):
        with mock.patch.dict(api._SEAL, {"working": True}):
            self.assertEqual(self._request("POST", "/api/index", {"roots": [str(self.root)]})[0], 409)

    def test_index_reads_stop_but_progress_stays_available_during_seal(self):
        with mock.patch.dict(api._SEAL, {"working": True}):
            self.assertEqual(self._request("GET", "/api/stats")[0], 409)
            self.assertEqual(self._request("GET", "/api/seal")[0], 200)

    def test_seal_refuses_while_index_read_is_in_flight(self):
        with api._index_access() as admitted:
            self.assertTrue(admitted)
            with mock.patch("core.vault_service.start_seal") as start:
                self.assertEqual(self._request("POST", "/api/seal", {"action": "on"})[0], 409)
                start.assert_not_called()

    def test_invalidated_inflight_result_not_cached(self):
        handler = mock.Mock()
        with api.STATE.search_lock:
            old_revision = api.STATE.search_revision
        api.clear_search_cache()
        api.Handler._send_search_result(handler, "stale", {"hits": []}, old_revision)
        handler._send.assert_called_once()
        with api.STATE.search_lock:
            self.assertNotIn("stale", api.STATE.search_cache)


class PreviewRegressionTests(unittest.TestCase):
    def test_pool_reopen_closes_idle_stores_from_previous_server(self):
        pool = api._ReadStores(limit=1)
        old = mock.Mock()
        new = mock.Mock()
        store = pool.acquire(lambda: old)
        pool.release(store)
        pool.reopen()
        old.close.assert_called_once()
        self.assertIs(pool.acquire(lambda: new), new)
        pool.release(new)
        pool.close_all()

    def test_encrypted_ocr_is_opened_in_both_preview_routes(self):
        key = vault.Vault(b"v" * 32)
        row = {"file_id": 1, "path": "img.png", "width": 10, "height": 20,
               "ocr_text": key.seal(b"invoice total")}
        store = mock.Mock()
        store._unseal_text.side_effect = store_sealed.unseal_text
        store.image_rows.return_value = [row]
        store.image_by_file_id.return_value = row
        store.file_by_id.return_value = {"path": "img.png", "kind": "image", "size": 1, "mtime": 1}
        store.conn.execute.return_value.fetchone.return_value = None
        store.file_text.return_value = ""
        with mock.patch.object(vault, "current", return_value=key):
            data = image_service.image_page(lambda: store, 10, 0, str)
            self.assertEqual(data["images"][0]["ocr"], "invoice total")
            result = image_service.file_preview(lambda: store, 1, 200, "", str)
            self.assertEqual(result["image"]["ocr"], "invoice total")

    def test_older_screenshots_not_hidden_by_unrelated_photos(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            model = HashingEmbedder()
            store = Store(root / "test.db", model.name, model.dim)
            try:
                store.conn.execute("INSERT INTO dirs(dir_id, path) VALUES (1, ?)", (str(root),))
                store.conn.executemany(
                    "INSERT INTO file_rows(id,dir_id,name,size,mtime,sha256,kind,indexed_at) "
                    "VALUES (?,1,?,1,?,x'01','image',?)",
                    [(1, "screenshot.png", 1, 1)] +
                    [(i, f"photo-{i}.png", i, i) for i in range(2, 75)],
                )
                store.commit()
                rows = user_data_service.recent_files(
                    lambda: store, 5, "screenshot", False, api.KIND_MAP,
                    api._looks_like_screenshot, str,
                )
                self.assertEqual([x["name"] for x in rows["recent"]], ["screenshot.png"])
            finally:
                # The service owns closing its input Store.
                try:
                    store.close()
                except Exception:
                    pass

    def test_ui_created_passphrase_can_seal_without_environment_secret(self):
        import os

        from core import store as store_module
        from core import vault_service
        from core.indexer import run_index

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = IndexConfig(home=root / "home")
            config.ensure_home()
            corpus = root / "corpus"
            corpus.mkdir()
            (corpus / "memo.txt").write_text("real sealing regression data", encoding="utf-8")
            model = HashingEmbedder()
            db = root / "index.db"
            with mock.patch.dict(os.environ):
                os.environ.pop(vault.PASSPHRASE_ENV, None)
                try:
                    store = Store(db, model.name, model.dim)
                    try:
                        run_index([corpus], config, store, model)
                    finally:
                        store.close()
                    vault.enable_passphrase(config.home, "temporary local test passphrase")
                    with mock.patch("core.embed.get_embedder", return_value=model):
                        _, status = vault_service.start_seal("on", db, config, lambda reason: None)
                        self.assertEqual(status, 202)
                        deadline = time.monotonic() + 15
                        while vault_service.SEAL_STATE["working"] and time.monotonic() < deadline:
                            time.sleep(0.01)
                    self.assertFalse(vault_service.SEAL_STATE["working"])
                    self.assertIsNone(vault_service.SEAL_STATE["error"])
                    self.assertTrue(vault_service.store_sealed(db))
                finally:
                    vault.install(None)
                    store_module.clear_bm25_cache()

    def test_current_key_is_bound_to_matching_vault_file(self):
        passphrase = "a temporary passphrase"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            other_home = root / "other"
            try:
                key = vault.enable_passphrase(home, passphrase)
                self.assertIs(vault.current_for(home), key)
                self.assertIsNone(vault.current_for(other_home))
                vault.key_path(home).write_bytes(b"changed")
                self.assertIsNone(vault.current_for(home))
            finally:
                vault.install(None)


if __name__ == "__main__":
    unittest.main()
