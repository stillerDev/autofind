"""The updater must refuse a checksum file that is not signed by the release key.

A hash alone only proves the download matches whatever the server said; a
signature proves the checksum file itself came from the release key holder.
"""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core import release_key, release_sign, updater


class _FakeResponse:
    def __init__(self, body: bytes):
        self._body = body

    def read(self, *args):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class SignedReleaseTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.key = Path(self._tmp.name) / "release-key.pem"
        self.public = release_sign.generate(self.key)
        self.body = b"MZ" + b"installer bytes" * 40
        self.digest = hashlib.sha256(self.body).hexdigest()
        self.sums = f"{self.digest}  AutoFind-win.exe\n".encode()
        self.signature = release_sign.sign_bytes(self.sums, self.key)

    def _release(self, with_sig: bool = True) -> dict:
        assets = [
            {"name": "AutoFind-win.exe", "size": len(self.body),
             "browser_download_url": "https://example.invalid/win.exe"},
            {"name": "SHA256SUMS", "size": len(self.sums),
             "browser_download_url": "https://example.invalid/SHA256SUMS"},
        ]
        if with_sig:
            assets.append({"name": release_sign.SIG_NAME,
                           "size": len(self.signature),
                           "browser_download_url": "https://example.invalid/SHA256SUMS.sig"})
        return {"tag_name": "v1.2.4", "assets": assets}

    def _run(self, release: dict, sums: bytes, signature: str | None, pinned: str):
        def fake_urlopen(req, timeout=0):
            url = req.full_url
            if url.endswith("/latest"):
                return _FakeResponse(json.dumps(release).encode())
            if url.endswith(release_sign.SIG_NAME):
                return _FakeResponse((signature or "").encode())
            return _FakeResponse(sums)

        with mock.patch.object(updater, "urlopen", new=fake_urlopen), \
                mock.patch.object(updater, "current_version", return_value="1.2.3"), \
                mock.patch.object(release_key, "PUBLIC_KEY_B64", pinned):
            return updater.check_update()

    def test_a_signed_checksum_file_is_verified(self):
        info = self._run(self._release(), self.sums, self.signature, self.public)
        self.assertIsNotNone(info)
        self.assertEqual(info["signature"], "verified")
        self.assertEqual(info["sha256"], self.digest)

    def test_a_swapped_binary_with_matching_sums_is_refused(self):
        tampered = f"{'0' * 64}  AutoFind-win.exe\n".encode()
        with self.assertRaises(updater.UpdateError) as caught:
            self._run(self._release(), tampered, self.signature, self.public)
        self.assertIn("signature", str(caught.exception).lower())

    def test_a_missing_signature_is_refused_when_the_build_pins_a_key(self):
        # Fail closed: a build that ships a pinned key is claiming "every
        # release is signed by this key". A release without the signature
        # cannot honour that claim, so it is not trusted at all.
        with self.assertRaises(updater.UpdateError) as caught:
            self._run(self._release(with_sig=False), self.sums, None, self.public)
        self.assertIn("unsigned", str(caught.exception).lower())

    def test_an_unpinned_build_says_so(self):
        info = self._run(self._release(), self.sums, self.signature, "")
        self.assertIsNotNone(info)
        self.assertEqual(info["signature"], "unpinned")

    def test_sums_without_a_signature_asset_still_hash_check(self):
        # Only a build with no key at all (a source checkout, a dev build)
        # gets here: there is nothing to verify against, so the hash is the
        # whole check and the state says so out loud.
        info = self._run(self._release(with_sig=False), self.sums, None, "")
        self.assertEqual(info["sha256"], self.digest)
        self.assertEqual(info["signature"], "missing")

    def test_a_release_without_sums_is_refused(self):
        release = {"tag_name": "v1.2.4", "assets": [
            {"name": "AutoFind-win.exe", "size": len(self.body),
             "browser_download_url": "https://example.invalid/win.exe"},
        ]}
        with self.assertRaises(updater.UpdateError) as caught:
            self._run(release, b"", None, self.public)
        self.assertIn("no SHA256SUMS", str(caught.exception))

    def test_an_empty_sums_file_is_refused(self):
        # A file that exists but lists nothing is the same as no file: the
        # hash lookup would silently return None and the download would be
        # verified by size alone.
        with self.assertRaises(updater.UpdateError) as caught:
            self._run(self._release(), b"# no hashes here\n", self.signature, "")
        self.assertIn("no hashes", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
