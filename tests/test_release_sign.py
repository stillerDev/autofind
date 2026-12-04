"""Release signatures: the checksum file must be signed by the pinned key.

Authenticode for the installer needs a certificate this project does not have.
The update channel does not: an Ed25519 signature over SHA256SUMS is enough to
stop a swapped binary from arriving with a matching checksum file.
"""

from __future__ import annotations

import base64
import os
import tempfile
import unittest
from pathlib import Path

from core import release_sign


class SigningTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.key = Path(self._tmp.name) / "release-key.pem"
        self.public = release_sign.generate(self.key)

    def test_a_signature_verifies_against_the_generated_public_key(self):
        data = b"abc123  AutoFind-win.exe\n"
        signature = release_sign.sign_bytes(data, self.key)
        self.assertTrue(release_sign.verify_bytes(data, signature, self.public))

    def test_tampered_data_fails(self):
        signature = release_sign.sign_bytes(b"original\n", self.key)
        self.assertFalse(release_sign.verify_bytes(b"tampered\n", signature, self.public))

    def test_another_key_does_not_verify(self):
        other_key = Path(self._tmp.name) / "other.pem"
        other_public = release_sign.generate(other_key)
        signature = release_sign.sign_bytes(b"payload\n", other_key)
        self.assertFalse(release_sign.verify_bytes(b"payload\n", signature, self.public))
        self.assertTrue(release_sign.verify_bytes(b"payload\n", signature, other_public))

    def test_garbage_and_empty_inputs_are_a_failed_verification(self):
        signature = release_sign.sign_bytes(b"payload\n", self.key)
        self.assertFalse(release_sign.verify_bytes(b"payload\n", "not base64!!", self.public))
        self.assertFalse(release_sign.verify_bytes(b"payload\n", "", self.public))
        self.assertFalse(release_sign.verify_bytes(b"payload\n", signature, ""))
        truncated = base64.b64encode(b"short").decode()
        self.assertFalse(release_sign.verify_bytes(b"payload\n", truncated, self.public))

    def test_public_key_is_thirty_two_bytes_base64(self):
        self.assertEqual(len(base64.b64decode(self.public)), 32)

    def test_private_key_file_is_not_world_readable(self):
        # Windows has no POSIX mode bits: chmod only flips the read-only flag
        # and the file is protected by the profile ACL instead. The assertion
        # is meaningful only where modes exist.
        if os.name == "nt":
            self.skipTest("Windows uses ACLs, not POSIX modes")
        mode = self.key.stat().st_mode & 0o777
        self.assertEqual(mode & 0o077, 0, f"key is readable by others: {oct(mode)}")


if __name__ == "__main__":
    unittest.main()
