"""Borrowed RGB image buffers retain exact pixels, features, thumbnails and handles."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np
from PIL import Image

from core.embed.visual import CLIP_DIM, ClipOnnx
from core.images import load_image, preprocess_for_ocr, thumbnail_bytes, visual_features


class BorrowRGBImagesTests(unittest.TestCase):
    def image(self, width=320, height=241):
        rng = np.random.default_rng(width + height)
        return Image.fromarray(rng.integers(0, 256, (height, width, 3), dtype=np.uint8))

    def compare(self, callback):
        with mock.patch.dict(os.environ, {'AUTOFIND_BORROW_RGB_IMAGES': '0'}):
            baseline = callback()
        with mock.patch.dict(os.environ, {'AUTOFIND_BORROW_RGB_IMAGES': '1'}):
            candidate = callback()
        return baseline, candidate

    def test_real_decode_exact_and_files_removable_while_pixels_alive(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            original = self.image()
            for ext, mode in (('png', 'RGB'), ('jpg', 'RGB'), ('bmp', 'RGB'), ('tiff', 'RGB'),
                              ('png', 'RGBA'), ('png', 'L'), ('gif', 'P'), ('jpg', 'CMYK')):
                path = root / f'{mode}.{ext}'
                original.convert(mode).save(path)
                baseline, candidate = self.compare(lambda path=path: load_image(path))
                self.assertIsNotNone(baseline)
                self.assertIsNotNone(candidate)
                self.assertEqual((candidate.mode, candidate.size, candidate.tobytes()),
                                 (baseline.mode, baseline.size, baseline.tobytes()))
                path.unlink()  # Windows: neither returned image may retain a file mapping.
                self.assertEqual(candidate.tobytes(), baseline.tobytes())
                baseline.close()
                candidate.close()
            original.close()

    def test_thumbnail_bytes_and_visual_vectors_exact_source_not_mutated(self):
        for width, height in ((13, 17), (999, 333), (333, 999), (800, 801), (1024, 1024)):
            for mode in ('RGB', 'RGBA', 'L'):
                image = self.image(width, height).convert(mode)
                original = image.tobytes()
                for size in (32, 127, 321):
                    baseline, candidate = self.compare(lambda image=image, size=size: thumbnail_bytes(image, size))
                    self.assertEqual(candidate, baseline)
                baseline, candidate = self.compare(lambda image=image: visual_features(image))
                np.testing.assert_array_equal(candidate, baseline)
                self.assertEqual((image.size, image.mode, image.tobytes()), ((width, height), mode, original))
                image.close()

    def test_ocr_resize_inversion_and_unchanged_rgb_copy(self):
        image = self.image(640, 480)
        source = image.tobytes()
        with mock.patch('core.images.MAX_PIXELS', 100000):
            for mode in ('rgb', 'gray'):
                for invert in (False, True):
                    for upscale in (False, True):
                        baseline, candidate = self.compare(
                            lambda mode=mode, invert=invert, upscale=upscale: preprocess_for_ocr(
                                image, mode, invert_dark=invert, upscale_small=upscale))
                        self.assertEqual((candidate.mode, candidate.size, candidate.tobytes()),
                                         (baseline.mode, baseline.size, baseline.tobytes()))
        with mock.patch.dict(os.environ, {'AUTOFIND_BORROW_RGB_IMAGES': '1'}):
            out = preprocess_for_ocr(image, mode='rgb', upscale_small=False)
        self.assertIsNot(out, image)
        out.putpixel((0, 0), (0, 0, 0))
        self.assertEqual(image.tobytes(), source)
        image.close()

    def test_clip_tensor_bit_exact_without_loading_real_model(self):
        image = self.image(640, 480)
        tensors = []

        class Session:
            def get_inputs(self):
                return [SimpleNamespace(name='pixel_values')]

            def run(self, _outputs, feed):
                tensors.append(feed['pixel_values'].copy())
                return [np.ones((1, CLIP_DIM), dtype=np.float32)]

        model = ClipOnnx.__new__(ClipOnnx)
        model._visual_session = Session()
        baseline, candidate = self.compare(lambda: model.encode_image(image))
        np.testing.assert_array_equal(baseline, candidate)
        np.testing.assert_array_equal(tensors[0], tensors[1])
        image.close()


def test_default_large_visual_borrow_is_bit_exact_and_read_only(monkeypatch, tmp_path):
    from core import images

    monkeypatch.setenv("AUTOFIND_BORROW_RGB_IMAGES", "0")
    rng = np.random.default_rng(2027)
    rgb = Image.fromarray(rng.integers(0, 256, (1001, 1003, 3), dtype=np.uint8))
    variants = [rgb, rgb.convert("RGBA"), rgb.convert("L"), rgb.convert("P"), rgb.convert("CMYK")]
    path = tmp_path / 'decoder.jpg'
    rgb.save(path)
    with Image.open(path) as decoder:
        variants.append(decoder)
        for source in variants:
            pixels = source.tobytes()
            with monkeypatch.context() as legacy:
                legacy.setattr(images, "_VISUAL_RGB_BORROW_MIN_PIXELS", 2**63)
                reference = images.visual_features(source)
            with mock.patch.object(images, "_rgb_for_read", wraps=images._rgb_for_read) as convert:
                actual = images.visual_features(source)
                if source is rgb:
                    convert.assert_not_called()
                else:
                    convert.assert_called_once_with(source)
            assert actual.tobytes() == reference.tobytes()
            assert source.tobytes() == pixels
    for source in variants[:-1]:
        source.close()
