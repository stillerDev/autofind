"""The ONNX E5 path: a missing tokenizer must be actionable, and a complete
pinned pack must really encode a query.

The second test is skipped on machines without the optional ONNX extras or
without a downloaded pack; here it exercises the real 118 MB model, which is
the only way to catch a tokenizer/ONNX mismatch that unit mocks cannot see.
The pack location is resolved at import time, before any test can redirect
`AUTOFIND_MODELS_DIR`, so a leaked environment cannot turn this into a flaky
failure.
"""

from __future__ import annotations

import importlib.util
import tempfile
import unittest
from pathlib import Path

from core import models
from core.embed.onnx_e5 import EmbedderUnavailable, OnnxE5

_HAVE_EXTRAS = bool(
    importlib.util.find_spec("onnxruntime") and importlib.util.find_spec("tokenizers")
)
_E5_DIR = models.pack_dir("e5")
_HAVE_PACK = models.verify_pack("e5") is None


class OnnxE5Tests(unittest.TestCase):
    def test_missing_tokenizer_points_to_the_download_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / "model.onnx").write_bytes(b"not a real model")
            with self.assertRaises(EmbedderUnavailable) as caught:
                OnnxE5(directory)
        self.assertIn("autofind model download e5", str(caught.exception))

    @unittest.skipUnless(_HAVE_EXTRAS, "optional ONNX extras are not installed")
    @unittest.skipUnless(_HAVE_PACK, "pinned e5 pack is not downloaded")
    def test_real_pack_encodes_a_normalized_query(self):
        if not (_E5_DIR / "model.onnx").is_file() or not (_E5_DIR / "tokenizer.json").is_file():
            self.skipTest(f"pack files disappeared from {_E5_DIR}")
        embedder = OnnxE5(_E5_DIR)
        vector = embedder.encode_query("бюджетный отчёт за квартал")
        self.assertEqual(vector.shape, (embedder.dim,))
        self.assertAlmostEqual(float((vector * vector).sum() ** 0.5), 1.0, places=4)


if __name__ == "__main__":
    unittest.main()
