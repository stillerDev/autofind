"""The embedder default must be explicit, not a hidden environment mutation.

Importing `core.config` used to call `os.environ.setdefault`, so every test and
every CLI call inherited `AUTOFIND_EMBEDDER=hashing` without asking for it.
"""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent


class EmbedderDefaultTests(unittest.TestCase):
    def test_importing_config_leaves_environment_alone(self):
        code = (
            "import os, sys; sys.path.insert(0, r'" + str(ROOT) + "'); "
            "import core.config; print(os.environ.get('AUTOFIND_EMBEDDER'))"
        )
        result = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, cwd=ROOT, check=True
        )
        self.assertEqual(result.stdout.strip(), "None")

    def test_auto_resolves_to_the_explicit_default(self):
        from core.embed import get_embedder

        with mock.patch.dict(os.environ, {"AUTOFIND_EMBEDDER": ""}):
            self.assertEqual(get_embedder("auto").name, "hashing-384")


if __name__ == "__main__":
    unittest.main()
