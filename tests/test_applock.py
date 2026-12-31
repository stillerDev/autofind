"""Server liveness: the lock is the truth, the port file is only a hint.

A stale `app.port` used to cost a full failed TCP connect (2 s on Windows)
before a cold CLI search fell back to the local index. The app's instance
lock answers the same question in microseconds.
"""

from __future__ import annotations

import argparse
import json
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from core import applock
from core.cli import _server_search
from core.config import IndexConfig


class LockTests(unittest.TestCase):
    def test_no_lock_file_means_no_server(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            self.assertFalse(applock.is_running(home))
            self.assertFalse(home.exists(), "asking must not create the data dir")

    def test_a_held_lock_means_a_server_is_alive(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            handle = applock.try_acquire(home)
            self.assertIsNotNone(handle)
            try:
                self.assertTrue(applock.is_running(home))
            finally:
                applock.release(handle)
            self.assertFalse(applock.is_running(home))

    def test_release_is_idempotent(self):
        applock.release(None)


class DeadServerTests(unittest.TestCase):
    def _args(self):
        return argparse.Namespace(
            query=["budget"], limit=5, offset=0, sort=None, kind=None, local=False
        )

    def test_a_stale_port_file_does_not_cost_a_connect(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            (home / "app.port").write_text("9", encoding="utf-8")
            config = IndexConfig(home=home)
            started = time.perf_counter()
            payload = _server_search(config, config.db_path, self._args())
            elapsed = time.perf_counter() - started
            self.assertIsNone(payload)
            # Without the lock check this is a ~2 s connect timeout on Windows.
            self.assertLess(elapsed, 0.5, f"dead server probe took {elapsed:.2f}s")

    def test_local_flag_skips_the_probe(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            (home / "app.port").write_text("9", encoding="utf-8")
            config = IndexConfig(home=home)
            args = self._args()
            args.local = True
            self.assertIsNone(_server_search(config, config.db_path, args))


class LiveServerTests(unittest.TestCase):
    def test_loopback_search_and_failure_fallbacks(self):
        requests = []
        response = {"status": 200, "body": b"", "redirect": None}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append(self.path)
                self.send_response(response["status"])
                if response["redirect"] is not None:
                    self.send_header("Location", response["redirect"])
                self.send_header("Content-Length", str(len(response["body"])))
                self.end_headers()
                self.wfile.write(response["body"])

            def log_message(self, format, *args):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            config = IndexConfig(home=home)
            lock = applock.try_acquire(home)
            self.assertIsNotNone(lock)
            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            (home / "app.port").write_text(str(server.server_port), encoding="utf-8")
            args = argparse.Namespace(
                query=["\u043e\u0442\u0447\u0435\u0442", "A&B"], limit=0, offset=7,
                sort="best", kind="text", local=False,
            )
            expected = {"hits": [{"name": "document"}], "ms": 2, "total": 1}
            try:
                response["body"] = json.dumps(expected).encode()
                # An unrelated system proxy must not be used by a loopback probe.
                with patch.dict("os.environ", {"HTTP_PROXY": "http://127.0.0.1:9", "NO_PROXY": ""}):
                    self.assertEqual(_server_search(config, config.db_path, args), expected)
                parts = urlsplit(requests[-1])
                self.assertEqual(parts.path, "/api/search")
                self.assertEqual(parse_qs(parts.query), {
                    "q": ["\u043e\u0442\u0447\u0435\u0442 A&B"], "limit": ["1"], "offset": ["7"],
                    "sort": ["best"], "kind": ["text"],
                })
                calls = len(requests)
                self.assertIsNone(_server_search(config, home / "other.db", args))
                self.assertEqual(len(requests), calls)
                for status, body in ((500, response["body"]), (200, b"not-json"),
                                     (200, b"[]"), (200, b'{"hits":[],"ms":3,"total":1}')):
                    with self.subTest(status=status, body=body):
                        response.update(status=status, body=body)
                        self.assertIsNone(_server_search(config, config.db_path, args))
                response.update(status=302, body=b"", redirect="/should-not-follow")
                calls = len(requests)
                self.assertIsNone(_server_search(config, config.db_path, args))
                self.assertEqual(len(requests), calls + 1)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=3)
                applock.release(lock)


if __name__ == "__main__":
    unittest.main()
