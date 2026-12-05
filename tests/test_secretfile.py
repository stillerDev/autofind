"""Key files: owner-only permissions, DPAPI wrapping, legacy migration."""

from __future__ import annotations

import os
import stat
import tempfile
import unittest
from pathlib import Path

from core import secretfile
from core.screen_memory import KEY_NAME, ScreenMemory

WINDOWS = os.name == "nt"


class PermissionTests(unittest.TestCase):
    def test_write_private_leaves_no_temp_file_behind(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "k"
            secretfile.write_private(path, b"x" * 32)
            self.assertEqual(path.read_bytes(), b"x" * 32)
            self.assertEqual([p.name for p in Path(tmp).iterdir()], ["k"])

    @unittest.skipIf(WINDOWS, "mode bits are the POSIX mechanism")
    def test_posix_mode_is_owner_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "k"
            secretfile.write_private(path, b"x" * 32)
            mode = stat.S_IMODE(path.stat().st_mode)
            self.assertEqual(mode, 0o600, f"expected 0600, got {oct(mode)}")

    @unittest.skipUnless(WINDOWS, "the ACL path only exists on Windows")
    def test_windows_acl_grants_only_the_current_user(self):
        import getpass
        import subprocess
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "k"
            secretfile.write_private(path, b"x" * 32)
            self.assertEqual(path.read_bytes(), b"x" * 32)
            result = subprocess.run(
                ["icacls", str(path)], capture_output=True, text=True, check=True,
                encoding="utf-8", errors="replace",
            )
            user = getpass.getuser()
            self.assertIn(user, result.stdout)
            # No inherited Everyone/Users group may keep read access.
            lower = result.stdout.lower()
            for group in ("everyone", "builtin\\users", "nt authority\\authenticated users"):
                self.assertNotIn(group, lower)


class WrapTests(unittest.TestCase):
    def test_a_raw_key_is_still_readable(self):
        # Backward compatibility: installs that predate wrapping must not lose
        # their screen history on upgrade.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "k"
            path.write_bytes(b"k" * 32)
            key, legacy = secretfile.read_key(path)
            self.assertEqual(key, b"k" * 32)
            self.assertEqual(legacy, WINDOWS)

    def test_garbage_is_not_a_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "k"
            path.write_bytes(b"not a key at all")
            self.assertEqual(secretfile.read_key(path), (None, False))

    def test_a_missing_file_is_not_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(secretfile.read_key(Path(tmp) / "nope"), (None, False))

    @unittest.skipUnless(WINDOWS, "DPAPI is Windows-only")
    def test_the_wrapped_form_is_not_the_key(self):
        key = b"k" * 32
        blob = secretfile.wrap(key)
        self.assertTrue(secretfile.is_wrapped(blob))
        self.assertNotIn(key, blob, "the raw key must not survive inside the blob")
        self.assertEqual(secretfile.unwrap(blob), key)

    @unittest.skipUnless(WINDOWS, "DPAPI is Windows-only")
    def test_a_dpapi_blob_cannot_be_read_without_the_account(self):
        # Simulating "another account" is not possible here; what can be
        # checked is that tampering is detected instead of yielding a key.
        blob = bytearray(secretfile.wrap(b"k" * 32))
        blob[-1] ^= 0xFF
        self.assertIsNone(secretfile.unwrap(bytes(blob)))


class ScreenMemoryKeyTests(unittest.TestCase):
    @unittest.skipUnless(WINDOWS, "DPAPI is Windows-only")
    def test_a_fresh_key_is_wrapped_on_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            memory = ScreenMemory(tmp)
            raw = (Path(tmp) / KEY_NAME).read_bytes()
            self.assertTrue(secretfile.is_wrapped(raw),
                            "a key stored next to the ciphertext must be wrapped")
            self.assertEqual(len(memory._key), 32)

    @unittest.skipUnless(WINDOWS, "DPAPI is Windows-only")
    def test_a_legacy_raw_key_is_migrated_in_place(self):
        with tempfile.TemporaryDirectory() as tmp:
            key = b"q" * 32
            (Path(tmp) / KEY_NAME).write_bytes(key)
            memory = ScreenMemory(tmp)
            self.assertEqual(memory._key, key, "the same key keeps old blobs readable")
            self.assertTrue(secretfile.is_wrapped((Path(tmp) / KEY_NAME).read_bytes()))

    def test_erase_removes_the_key_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            memory = ScreenMemory(tmp)
            memory.erase_all()
            self.assertFalse((Path(tmp) / KEY_NAME).exists())


if __name__ == "__main__":
    unittest.main()
