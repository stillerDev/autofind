"""Reuse of the decoded image preserves OCR settings, payloads and source pixels."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from PIL import Image, ImageDraw, ImageFont

from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.images import load_image
from core.index_extract import _extract_image_job
from core.ocr import OcrResult, OcrUnavailable, WindowsOcr, ocr_image, ocr_page, result_dict


class ReuseOCRImageTests(unittest.TestCase):
    def test_worker_routes_exact_arguments_and_persistence_payload(self):
        image = Image.new('RGB', (120, 80), (21, 42, 63))
        original = image.tobytes()
        boxes = [{'x': 1, 'y': 2, 'w': 3, 'h': 4, 'text': 'Invoice'}]
        result = OcrResult('Invoice document search content', 'synthetic-engine', 0.9, ['Invoice'], boxes)
        entry = SimpleNamespace(path='synthetic.png', size=100, mtime=1.0, kind='image')
        with tempfile.TemporaryDirectory() as tmp:
            config = IndexConfig(home=Path(tmp) / 'home', ocr_enabled=True, ocr_engine='synthetic-engine',
                                 ocr_languages='eng', ocr_cjk=True, ocr_cjk_model='synthetic-model',
                                 ocr_cjk_keys='synthetic-keys')
            outputs = []
            for mode in ('0', '1'):
                with (mock.patch.dict(os.environ, {'AUTOFIND_REUSE_OCR_IMAGE': mode}),
                      mock.patch('core.index_extract.load_image', return_value=image) as load,
                      mock.patch('core.index_extract.sha256_file', return_value=b'digest'),
                      mock.patch('core.index_extract._worker_twin_image', return_value=None),
                      mock.patch('core.index_extract.lifespan.on_battery', return_value=False),
                      mock.patch('core.index_extract.ocr_image', return_value=result) as path_ocr,
                      mock.patch('core.index_extract.ocr_page', return_value=result) as page_ocr,
                      mock.patch('core.index_extract._worker_visual', return_value=None),
                      mock.patch('core.index_extract._worker_embedder', return_value=HashingEmbedder())):
                    payload = _extract_image_job(entry, config)
                    load.assert_called_once_with(entry.path)
                    kwargs = {'cjk': True, 'cjk_model': 'synthetic-model', 'cjk_keys': 'synthetic-keys'}
                    if mode == '1':
                        page_ocr.assert_called_once_with(image, 'eng', 'synthetic-engine', **kwargs)
                        path_ocr.assert_not_called()
                    else:
                        path_ocr.assert_called_once_with(entry.path, 'eng', 'synthetic-engine', **kwargs)
                        page_ocr.assert_not_called()
                    payload.pop('timing')
                    outputs.append(payload)
            self.assertEqual(outputs[0], outputs[1])
            self.assertEqual(image.tobytes(), original)

    def test_page_preparation_is_independent_even_with_mutating_engine(self):
        image = Image.new('RGB', (1200, 100), (90, 110, 150))
        original = image.tobytes()

        class MutableEngine:
            name = 'synthetic-mutable'
            preprocess_mode = 'rgb'

            def recognize(self, prepared):
                prepared.putpixel((0, 0), (0, 0, 0))
                return OcrResult('Synthetic OCR result', self.name)

        with (mock.patch.dict(os.environ, {'AUTOFIND_BORROW_RGB_IMAGES': '1'}),
              mock.patch.dict('core.ocr._CACHE', clear=True),
              mock.patch('core.ocr.get_engine', return_value=MutableEngine())):
            self.assertEqual(ocr_page(image, preferred='synthetic-mutable', cjk=False).text,
                             'Synthetic OCR result')
        self.assertEqual(image.tobytes(), original)

    def test_unavailable_page_still_indexes_visual_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            image = Image.new('RGB', (64, 64), 'white')
            config = IndexConfig(home=Path(tmp) / 'home', ocr_enabled=True)
            entry = SimpleNamespace(path='synthetic.png', size=100, mtime=1.0, kind='image')
            with (mock.patch.dict(os.environ, {'AUTOFIND_REUSE_OCR_IMAGE': '1'}),
                  mock.patch('core.index_extract.load_image', return_value=image),
                  mock.patch('core.index_extract.sha256_file', return_value=b'digest'),
                  mock.patch('core.index_extract._worker_twin_image', return_value=None),
                  mock.patch('core.index_extract.lifespan.on_battery', return_value=False),
                  mock.patch('core.index_extract.ocr_page', side_effect=OcrUnavailable('synthetic unavailable')),
                  mock.patch('core.index_extract._worker_visual', return_value=None),
                  mock.patch('core.index_extract._worker_embedder', return_value=HashingEmbedder())):
                result = _extract_image_job(entry, config)
            self.assertEqual(result['ocr_text'], '')
            self.assertIsNone(result['ocr_boxes'])
            self.assertTrue(result['thumb'])
            self.assertTrue(result['visual'])

    @unittest.skipUnless(WindowsOcr().available(), 'Windows OCR engine unavailable')
    def test_real_windows_ocr_path_and_page_exact_text_and_boxes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'sample.png'
            image = Image.new('RGB', (1600, 600), 'white')
            draw = ImageDraw.Draw(image)
            try:
                font = ImageFont.truetype(r'C:\Windows\Fonts\segoeui.ttf', 54)
            except OSError:
                self.skipTest('Windows test font unavailable')
            draw.text((40, 100), 'Synthetic Invoice Report 12345', font=font, fill='black')
            draw.text((40, 200), 'Customer Alpha Amount 67890', font=font, fill='black')
            image.save(path)
            loaded = load_image(path)
            self.assertIsNotNone(loaded)
            before = loaded.tobytes()
            kwargs = {'languages_hint': 'eng', 'preferred': 'windows-ocr', 'cjk': False}
            with mock.patch.dict(os.environ, {'AUTOFIND_BORROW_RGB_IMAGES': '1'}):
                baseline = ocr_image(path, **kwargs)
                candidate = ocr_page(loaded, **kwargs)
            self.assertTrue(baseline.text)
            self.assertEqual(result_dict(candidate), result_dict(baseline))
            self.assertEqual(loaded.tobytes(), before)
            path.unlink()
