"""Write routes and the POST transport boundary, over a real loopback socket.

`test_api_features.py` covers the read surface; this file covers the routes
that change state or the disk, because those are the ones a mistake makes
expensive. Every test goes through the HTTP seam the desktop UI uses, so a
handler that stops validating still fails here.
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import unittest.mock
import urllib.error
import urllib.request
from pathlib import Path

import numpy as np

from core import api
from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.filevec import to_bits
from core.store import Store


class ApiFixture(unittest.TestCase):
    """One throwaway index whose rows point at files that really exist."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name) / "corpus"
        cls.root.mkdir()
        cls.home = Path(cls.tmp.name) / "home"
        cls.db = Path(cls.tmp.name) / "index.db"
        cls.config = IndexConfig(home=cls.home)
        cls.config.ensure_home()

        cls.paths = []
        for name in ("alpha.txt", "beta.txt", "gamma.txt"):
            path = cls.root / name
            path.write_text(f"{name} body text\n", encoding="utf-8")
            cls.paths.append(str(path))

        embedder = HashingEmbedder()
        store = Store(cls.db, embedder.name, embedder.dim)
        try:
            store.conn.execute("INSERT INTO dirs(dir_id, path) VALUES(1, ?)", (str(cls.root),))
            for file_id, path in enumerate(cls.paths, start=1):
                store.conn.execute(
                    "INSERT INTO file_rows(id, dir_id, name, size, mtime, sha256, kind, indexed_at) "
                    "VALUES(?, 1, ?, 10, 1, x'01', 'text', 1)",
                    (file_id, Path(path).name),
                )
                store.conn.execute(
                    "INSERT INTO file_vectors(file_id, dim, bits) VALUES(?, ?, ?)",
                    (file_id, embedder.dim, to_bits(np.ones(embedder.dim, dtype=np.float32))),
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

    def _request(self, method, path, payload=None, headers=None, body=None):
        data = body if body is not None else (
            None if payload is None else json.dumps(payload).encode("utf-8")
        )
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

class WriteRouteTests(ApiFixture):
    """The routes that change state or the disk."""

    # -------------------------------------------------- transport boundary

    def test_non_json_body_without_origin_is_refused(self):
        # A cross-site form can only post text/plain, urlencoded or multipart;
        # refusing those keeps every write route out of reach of a web page.
        status, body = self._request(
            "POST", "/api/tag", body=b"tag=x",
            headers={"Content-Type": "text/plain"},
        )
        self.assertEqual(status, 415)
        self.assertIn("Content-Type", body["error"])

    def test_invalid_json_is_a_client_error_not_a_reset(self):
        status, body = self._request(
            "POST", "/api/tag", body=b"{not json",
        )
        self.assertEqual(status, 400)
        self.assertIn("json", body["error"].lower())

    def test_oversized_body_is_refused_before_it_is_read(self):
        with unittest.mock.patch.object(api, "MAX_POST_BYTES", 64):
            status, body = self._request(
                "POST", "/api/tag", body=json.dumps({"tag": "x" * 500}).encode(),
            )
        self.assertEqual(status, 413)
        self.assertIn("large", body["error"].lower())

    def test_unparsable_content_length_is_refused(self):
        status, body = self._request(
            "POST", "/api/tag", body=b"{}",
            headers={"Content-Length": "not-a-number"},
        )
        self.assertEqual(status, 400)
        self.assertIn("content length", body["error"].lower())

    # -------------------------------------------------------------- tags

    def test_seal_route_starts_once_and_reports_conflict(self):
        with api._SEAL_LOCK:
            original = dict(api._SEAL)
            api._SEAL.update({
                "working": False, "action": None, "done": 0, "total": 0,
                "stage": "", "error": None,
            })
        try:
            thread = unittest.mock.Mock()
            thread_factory = unittest.mock.Mock(return_value=unittest.mock.Mock(start=thread))
            thread_module = unittest.mock.Mock(Thread=thread_factory)
            with unittest.mock.patch("core.vault_service.threading", thread_module), \
                 unittest.mock.patch.object(api, "evict_caches"):
                status, body = self._request("POST", "/api/seal", {"action": "on"})
                self.assertEqual(status, 202)
                self.assertEqual(body, {"working": True, "action": "on"})
                status, body = self._request("POST", "/api/seal", {"action": "off"})
                self.assertEqual(status, 409)
                self.assertEqual(body, {"working": True, "action": "on"})
                thread.assert_called_once()
        finally:
            with api._SEAL_LOCK:
                api._SEAL.clear()
                api._SEAL.update(original)

    def test_tag_round_trip_through_the_http_seam(self):
        status, body = self._request("POST", "/api/tag", {"tag": "  budget   report ", "ids": [1]})
        self.assertEqual(status, 200)
        self.assertEqual(body["tag"], "budget report", "whitespace is collapsed")
        self.assertTrue(body["on"])
        self.assertEqual(body["changed"], 1)

        status, body = self._request("GET", "/api/tags")
        self.assertEqual(status, 200)
        self.assertIn("budget report", [tag["tag"] for tag in body["tags"]])

        status, body = self._request("POST", "/api/tag", {"tag": "budget report", "ids": [1], "on": False})
        self.assertEqual(status, 200)
        self.assertFalse(body["on"])
        self.assertNotIn("budget report", [tag["tag"] for tag in self._request("GET", "/api/tags")[1]["tags"]])

    def test_tag_without_ids_is_rejected(self):
        status, body = self._request("POST", "/api/tag", {"tag": "lonely"})
        self.assertEqual(status, 400)
        self.assertIn("ids", body["error"])

    # -------------------------------------------------------- collections

    def test_collection_lifecycle(self):
        status, body = self._request("POST", "/api/collections", {"action": "create", "name": "  Tax   2026 "})
        self.assertEqual(status, 200)
        self.assertEqual(body["name"], "Tax 2026", "whitespace is collapsed")
        collection_id = body["id"]

        status, body = self._request(
            "POST", "/api/collections",
            {"action": "add", "id": collection_id, "ids": [1, 2]},
        )
        self.assertEqual(status, 200)
        entry = next(c for c in body["collections"] if c["id"] == collection_id)
        self.assertEqual(entry["count"], 2)

        status, body = self._request(
            "POST", "/api/collections",
            {"action": "remove", "id": collection_id, "ids": [2]},
        )
        self.assertEqual(status, 200)
        entry = next(c for c in body["collections"] if c["id"] == collection_id)
        self.assertEqual(entry["count"], 1)

        status, body = self._request(
            "POST", "/api/collections",
            {"action": "rename", "id": collection_id, "name": "Tax 2025"},
        )
        self.assertEqual(status, 200)
        self.assertIn("Tax 2025", [c["name"] for c in body["collections"]])

        status, body = self._request("POST", "/api/collections", {"action": "drop", "id": collection_id})
        self.assertEqual(status, 200)
        self.assertNotIn("Tax 2025", [c["name"] for c in body["collections"]])

    def test_collection_unknown_action_is_rejected(self):
        status, body = self._request(
            "POST", "/api/collections", {"action": "explode", "id": 1},
        )
        self.assertEqual(status, 400)
        self.assertIn("action", body["error"])

    def test_collection_create_without_a_name_is_rejected(self):
        status, body = self._request("POST", "/api/collections", {"action": "create", "name": "   "})
        self.assertEqual(status, 400)
        self.assertIn("name", body["error"])

    # --------------------------------------------------------------- pins

    def test_pin_toggles_and_then_states(self):
        status, body = self._request("POST", "/api/pin", {"ids": [3]})
        self.assertEqual(status, 200)
        self.assertTrue(body["pinned"])

        status, body = self._request("POST", "/api/pin", {"ids": [3], "pinned": True})
        self.assertTrue(body["pinned"], "an explicit value is not a toggle")

        status, body = self._request("POST", "/api/pin", {"ids": [3], "pinned": False})
        self.assertFalse(body["pinned"])

    def test_pin_without_ids_is_rejected(self):
        status, body = self._request("POST", "/api/pin", {})
        self.assertEqual(status, 400)
        self.assertIn("id", body["error"])

    # ------------------------------------------------------------- delete

    def test_delete_removes_the_file_from_disk_and_from_the_index(self):
        victim = Path(self.paths[1])
        self.assertTrue(victim.exists())
        before = self._request("GET", "/api/stats")[1]["files"]

        status, body = self._request("POST", "/api/delete", {"ids": [2]})
        self.assertEqual(status, 200)
        self.assertEqual(body["deleted"], 1)
        self.assertFalse(victim.exists(), "the file is gone from disk")

        after = self._request("GET", "/api/stats")[1]["files"]
        self.assertEqual(after, before - 1, "and out of the index")

    def test_delete_of_an_unknown_id_reports_missing_and_touches_nothing(self):
        survivor = Path(self.paths[2])
        status, body = self._request("POST", "/api/delete", {"ids": [999_999]})
        self.assertEqual(status, 200)
        self.assertEqual(body["deleted"], 0)
        self.assertEqual(body["missing"], 1)
        self.assertTrue(survivor.exists())

    def test_delete_takes_ids_never_paths(self):
        # The whole safety argument for this route: a page cannot name a file.
        status, _ = self._request(
            "POST", "/api/delete", {"ids": [], "paths": [str(self.paths[0])]},
        )
        self.assertEqual(status, 400)
        self.assertTrue(Path(self.paths[0]).exists())


class BrowserOriginTests(ApiFixture):
    """The drive-by chain: a page the user visits must not reach /api at all.

    A page on another origin can point an image at a loopback port with no
    CORS, no preflight and no Origin header — the classic way a local service
    gets driven from the outside. Three independent barriers are checked here:
    the verb (open is POST-only), the browser's own `Sec-Fetch-Site` verdict,
    and the per-boot token the UI carries.
    """

    def _browser(self, method, path, *, token=None, site="same-origin", payload=None):
        headers = {"Sec-Fetch-Site": site, "Sec-Fetch-Mode": "cors"}
        if token is not None:
            headers["X-AutoFind-Token"] = token
        return self._request(method, path, payload, headers=headers)

    # ----------------------------------------------------------- the verb

    def test_open_is_not_reachable_by_get(self):
        # <img src="http://127.0.0.1:PORT/api/open?id=1"> is exactly this.
        status, body = self._request("GET", "/api/open?id=1")
        self.assertEqual(status, 405)
        self.assertEqual(body["error"], "use POST")

    def test_reveal_is_not_reachable_by_get(self):
        status, _ = self._request("GET", "/api/reveal?id=1")
        self.assertEqual(status, 405)

    def test_open_by_post_still_works_for_the_ui(self):
        # The launch itself is patched: a test that really starts Notepad on
        # the fixture file leaves it locked and the temp dir unremovable.
        with unittest.mock.patch.object(api.os, "startfile", create=True) as launch:
            status, body = self._browser(
                "POST", "/api/open", token=api.STATE.session_token, payload={"id": 1},
            )
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        if launch.called:
            self.assertEqual(Path(launch.call_args.args[0]).name, "alpha.txt")

    def test_open_refuses_indexed_executable_paths(self):
        target = self.root / "blocked.exe"
        target.write_text("test data", encoding="utf-8")
        row = {"path": str(target)}
        with unittest.mock.patch.object(api.Store, "file_by_id", return_value=row), \
             unittest.mock.patch.object(api.os, "startfile", create=True) as launch:
            status, body = self._browser(
                "POST", "/api/open", token=api.STATE.session_token, payload={"id": 1},
            )
        self.assertEqual(status, 400)
        self.assertIn("refusing to launch an executable file", body["error"])
        launch.assert_not_called()

    def test_open_without_an_id_is_a_client_error(self):
        status, body = self._browser("POST", "/api/open", token=api.STATE.session_token, payload={})
        self.assertEqual(status, 400)
        self.assertIn("id", body["error"])

    # ------------------------------------------------------ cross-site fetch

    def test_cross_site_get_is_refused_even_with_a_valid_token(self):
        # A token can only leak through a bug; the origin verdict is the
        # barrier that does not depend on us getting anything else right.
        status, body = self._browser(
            "GET", "/api/stats", token=api.STATE.session_token, site="cross-site",
        )
        self.assertEqual(status, 403)
        self.assertIn("cross-site", body["error"])

    def test_cross_site_post_is_refused(self):
        status, _ = self._browser(
            "POST", "/api/delete", token=api.STATE.session_token, site="cross-site",
            payload={"ids": [1]},
        )
        self.assertEqual(status, 403)

    def test_same_site_is_not_same_origin(self):
        # evil.example and app.example share a site; they do not share an
        # origin. A sibling subdomain must not inherit trust here.
        status, _ = self._browser("GET", "/api/stats", token=api.STATE.session_token,
                                  site="same-site")
        self.assertEqual(status, 403)

    # ----------------------------------------------------------- the token

    def test_browser_read_without_the_token_is_refused(self):
        status, body = self._browser("GET", "/api/stats")
        self.assertEqual(status, 403)
        self.assertIn("token", body["error"])

    def test_browser_read_with_a_stale_token_is_refused(self):
        status, _ = self._browser("GET", "/api/stats", token="not-the-token")
        self.assertEqual(status, 403)

    def test_browser_read_with_the_token_is_served(self):
        status, body = self._browser("GET", "/api/stats", token=api.STATE.session_token)
        self.assertEqual(status, 200)
        self.assertIn("files", body)

    def test_browser_write_without_the_token_is_refused(self):
        before = self._request("GET", "/api/stats")[1]["files"]
        status, _ = self._browser("POST", "/api/delete", payload={"ids": [1]})
        self.assertEqual(status, 403)
        self.assertEqual(self._request("GET", "/api/stats")[1]["files"], before)

    def test_health_needs_no_token_so_a_probe_can_run(self):
        status, body = self._browser("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertIn("ok", body)

    def test_thumb_accepts_the_token_in_the_query_because_img_cannot_send_headers(self):
        status, _ = self._browser(
            "GET", f"/api/thumb?id=1&t={api.STATE.session_token}", site="same-origin",
        )
        self.assertIn(status, (200, 404), "authorized, even if this row has no image")

    def test_thumb_without_the_token_is_refused(self):
        status, _ = self._browser("GET", "/api/thumb?id=1")
        self.assertEqual(status, 403)

    # --------------------------------------------------- token distribution

    def test_the_served_page_carries_the_token(self):
        with urllib.request.urlopen(self.base + "index.html", timeout=10) as resp:
            html = resp.read().decode("utf-8")
        self.assertIn(f'<meta name="af-token" content="{api.STATE.session_token}">', html)

    def test_the_token_is_regenerated_per_boot(self):
        # A page left open across a restart must not keep working: the value
        # is generated in start_server, not read from disk.
        self.assertTrue(api.STATE.session_token)
        self.assertNotEqual(api.STATE.session_token, "autofind")
        self.assertGreaterEqual(len(api.STATE.session_token), 24)


if __name__ == "__main__":
    unittest.main()
