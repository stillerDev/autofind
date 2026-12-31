from __future__ import annotations

import unittest
from unittest import mock

from core import store_sealed
from core import vault as vault_mod


class StoreSealedTests(unittest.TestCase):
    def test_image_and_ocr_helpers_preserve_plaintext_and_sealed_roundtrips(self):
        vault = vault_mod.Vault(b"v" * 32)
        with mock.patch.object(vault_mod, "current", return_value=vault):
            thumb, ocr = store_sealed.seal_pair(True, b"pixels", "invoice")
            boxes = store_sealed.seal_optional_text(True, '{"lines":[]}')
            self.assertEqual(store_sealed.open_blob(thumb), b"pixels")
            self.assertEqual(store_sealed.unseal_text(ocr), "invoice")
            self.assertEqual(store_sealed.unseal_text(boxes), '{"lines":[]}')

        self.assertEqual(store_sealed.seal_pair(False, b"legacy", "text"), (b"legacy", "text"))
        self.assertEqual(store_sealed.unseal_text("legacy plaintext"), "legacy plaintext")
        self.assertEqual(store_sealed.open_blob(b"legacy bytes"), b"legacy bytes")


if __name__ == "__main__":
    unittest.main()
