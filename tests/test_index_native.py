from __future__ import annotations

import os
import sys
import types
import unittest
from unittest import mock

from core import index_native


class NativeReaderSelectionTests(unittest.TestCase):
    def setUp(self):
        self.state = index_native._NATIVE, index_native._NATIVE_READ
        index_native._NATIVE = None
        index_native._NATIVE_READ = None

    def tearDown(self):
        index_native._NATIVE, index_native._NATIVE_READ = self.state

    def _fake_native(self):
        module = types.ModuleType("afnative")
        module.read_text_digest = lambda path, cap: ("crt", b"digest")
        module.read_text_digest_win32 = lambda path, cap: ("win32", b"digest")
        return module

    def test_environment_switch_disables_optional_reader(self):
        fake = self._fake_native()
        with (
            mock.patch.dict(sys.modules, {"afnative": fake}),
            mock.patch.dict(os.environ, {"AUTOFIND_NO_NATIVE": "1"}),
        ):
            self.assertIsNone(index_native.native_text())
            self.assertIsNone(index_native.native_reader())

    def test_selects_windows_reader_by_default(self):
        fake = self._fake_native()
        with (
            mock.patch.dict(sys.modules, {"afnative": fake}),
            mock.patch.dict(os.environ, {"AUTOFIND_NO_NATIVE": "", "AUTOFIND_NATIVE_CRT": ""}),
        ):
            self.assertIs(index_native.native_text(), fake)
            self.assertEqual(index_native.native_reader()("a", 1), ("win32", b"digest"))

    def test_optional_reader_capability_is_explicit(self):
        fake = self._fake_native()
        with (
            mock.patch.dict(sys.modules, {"afnative": fake}),
            mock.patch.dict(os.environ, {"AUTOFIND_NO_NATIVE": "", "AUTOFIND_NATIVE_CRT": ""}),
        ):
            self.assertIsNotNone(index_native.native_reader())
            self.assertFalse(index_native.native_read_hints())
            fake.READ_HINTS = 1
            self.assertTrue(index_native.native_read_hints())

    def test_crt_switch_selects_legacy_reader(self):
        fake = self._fake_native()
        with (
            mock.patch.dict(sys.modules, {"afnative": fake}),
            mock.patch.dict(os.environ, {"AUTOFIND_NO_NATIVE": "", "AUTOFIND_NATIVE_CRT": "1"}),
        ):
            self.assertEqual(index_native.native_reader()("a", 1), ("crt", b"digest"))


if __name__ == "__main__":
    unittest.main()
