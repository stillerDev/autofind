"""The benchmark must work on any machine, not only on the author's.

The old file hard-coded `C:\\Users\\h1ile\\...` for both index roots and the
ripgrep lookup. On another account it silently measured nothing: roots did
not exist and `rg` was never found, so the whole MCP value report was empty.
"""

from __future__ import annotations

import os
import unittest
from pathlib import Path
from unittest import mock

from tools import mcp_value_bench as bench


class BenchPathTests(unittest.TestCase):
    def test_no_personal_absolute_paths_in_source(self):
        source = Path(bench.__file__).read_text(encoding="utf-8")
        self.assertNotIn("C:\\Users\\h1ile", source)

    def test_roots_are_derived_from_home(self):
        home = Path.home()
        self.assertEqual(
            bench.ROOTS,
            [home / "Documents", home / "Downloads", home / "Desktop"],
        )

    def test_rg_candidates_are_built_from_environment(self):
        candidates = bench.rg_candidates()
        self.assertTrue(candidates)
        self.assertTrue(all(isinstance(path, Path) for path in candidates))
        local = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        self.assertTrue(any(str(local) in str(path) for path in candidates))

    def test_rg_env_override_is_honoured(self):
        with mock.patch.dict(os.environ, {"AUTOFIND_RG": "D:/tools/rg.exe"}):
            self.assertEqual(bench.rg_candidates()[0], Path("D:/tools/rg.exe"))


if __name__ == "__main__":
    unittest.main()
