"""Regression tests for the packaging surface that does not need signing."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _version() -> str:
    for line in (ROOT / "core" / "__version__.py").read_text(encoding="utf-8").splitlines():
        if line.startswith("__version__"):
            return line.split("=", 1)[1].strip().strip("\"'")
    raise AssertionError("core/__version__.py has no __version__")


class ScoopManifestTests(unittest.TestCase):
    def test_manifest_tracks_the_release_archive(self):
        path = ROOT / "packaging" / "scoop" / "autofind.json"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        version = _version()
        self.assertEqual(manifest["version"], version)
        self.assertIn(f"autofind-{version}.zip", manifest["url"])
        self.assertEqual(manifest["extract_dir"], f"autofind-{version}")
        self.assertEqual(manifest["hash"], "#{sha256}")
        self.assertIn("checkver", manifest)
        self.assertIn("autoupdate", manifest)

    def test_per_user_installers_never_touch_machine_hives(self):
        for name in ("install-user.ps1", "uninstall-user.ps1"):
            text = (ROOT / "packaging" / name).read_text(encoding="utf-8")
            self.assertNotIn("HKLM", text)
            self.assertNotIn("RequireAdministrator", text)
            self.assertIn("HKCU", text)


if __name__ == "__main__":
    unittest.main()
