"""Server liveness: the lock is the truth, the port file is only a hint.

A stale `app.port` used to cost a full failed TCP connect (2 s on Windows)
before a cold CLI search fell back to the local index. The app's instance
lock answers the same question in microseconds.
"""

from __future__ import annotations

import argparse
import tempfile
import time
import unittest
from pathlib import Path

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


if __name__ == "__main__":
    unittest.main()
