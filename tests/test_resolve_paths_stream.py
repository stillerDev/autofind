"""Path resolution must preserve casefold, separator and collision semantics."""
from __future__ import annotations

import random
import re
import tempfile
import unittest
from pathlib import Path

from core.store import Store, normalize_path


def reference(path: str) -> str:
    return re.sub(r'/{2,}', '/', path.replace('\\', '/')).rstrip('/').casefold()


class ResolvePathsStreamTests(unittest.TestCase):
    def test_normalization_exact_for_repeated_mixed_unicode_and_empty_paths(self):
        rng = random.Random(21)
        alphabet = 'AazZ/\\\u00df\u0130\u00c9\u6c49\u5b57\U00010400 .:'
        for path in ['', '/', '///', '\\\\server\\path', 'C:\\',
                     *(''.join(rng.choices(alphabet, k=rng.randrange(100))) for _ in range(5000))]:
            self.assertEqual(normalize_path(path), reference(path))

    def test_streaming_matches_full_dictionary_including_collisions_and_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            with Store(Path(tmp) / 'index.db', ram_bm25=False) as store:
                for path in ('C:\\Synthetic\\Stra\u00dfe.txt',
                             'c:/synthetic/STRASSE.txt',
                             'C:/Synthetic/\u00c9\u6c49\u5b57.PDF',
                             'C:/Synthetic/unique.txt',
                             'D:\\Elsewhere\\rare.txt'):
                    store.upsert_file(path, 1, 0, '0' * 64, 'text')
                wanted = ['C://SYNTHETIC//strasse.txt/', 'c:/synthetic/stra\u00dfe.txt',
                          'c:/synthetic/\u00e9\u6c49\u5b57.pdf', 'C:/Synthetic/unique.txt',
                          'D:/Elsewhere/rare.txt', 'C:/missing', '', 'c:/synthetic/stra\u00dfe.txt']
                old = {reference(row['path']): int(row['id']) for row in
                       store.conn.execute('SELECT id,path FROM files').fetchall()}
                expected = {path: old[reference(path)] for path in wanted if reference(path) in old}
                self.assertEqual(list(store.resolve_paths(wanted).items()), list(expected.items()))
                self.assertEqual(store.resolve_paths([]), {})
                self.assertEqual(store.resolve_paths(['missing']), {})
