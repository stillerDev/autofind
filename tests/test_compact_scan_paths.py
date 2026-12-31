"""Exact compact path membership and single-root shared scan/prune behavior."""
from __future__ import annotations

import os
import random
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core.compact_paths import CompactPathSet
from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.indexer import run_index
from core.scanner import iter_entries
from core.store import Store


class CompactPathTests(unittest.TestCase):
    def test_exact_membership_for_interleaved_and_mixed_unicode_paths(self):
        rng = random.Random(7)
        prefixes = ['', '/', '\\', 'C:/docs/', 'C:\\docs\\', 'c:/docs/',
                    '\\\\server\\share\\', '/\u00df/\u6c49\u5b57/', 'mixed/\\/']
        names = ['', 'a', 'A', '\u00df', 'ss', '\U00010400', 'x\\y', 'x/y', 'x//y']
        universe = [prefix + name for prefix in prefixes for name in names]
        universe += [f'/different/{i}/singleton' for i in range(1000)]
        stream = [*universe, *rng.choices(universe, k=7000)]
        compact = CompactPathSet()
        reference = set()
        for i, path in enumerate(stream):
            self.assertEqual(path in compact, path in reference)
            compact.add(path)
            reference.add(path)
            if i % 97 == 0:
                self.assertEqual(len(compact), len(reference))
                for query in rng.choices(universe, k=25):
                    self.assertEqual(query in compact, query in reference)
        self.assertEqual(len(compact), len(reference))
        self.assertTrue(all(path in compact for path in reference))
        self.assertNotIn('/missing/file', compact)

    def test_shared_scanner_set_preserves_single_root_exact_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for i in range(40):
                folder = root / str(i // 8)
                folder.mkdir(exist_ok=True)
                (folder / f'{i}.txt').write_text('Synthetic content enough to index')
            options = {'privacy': False, 'min_bytes': 0}
            with mock.patch.dict(os.environ, {'AUTOFIND_COMPACT_SCAN_PATHS': '0'}):
                baseline = list(iter_entries([root], **options))
            seen = CompactPathSet()
            with mock.patch.dict(os.environ, {'AUTOFIND_COMPACT_SCAN_PATHS': '1'}):
                candidate = list(iter_entries([root], seen_paths=seen, **options))
            self.assertEqual(candidate, baseline)
            self.assertEqual(len(seen), len(candidate))
            self.assertTrue(all(entry.path in seen for entry in candidate))

    def test_actual_prune_single_and_overlapping_root_parity(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / 'docs'
            nested = root / 'nested'
            other_root = base / 'other'
            nested.mkdir(parents=True)
            other_root.mkdir()
            files = [root / 'first.txt', nested / 'second.txt', other_root / 'preserved.txt']
            for path in files:
                path.write_text('Synthetic document text ' * 3)
            for roots in ([root], [nested, root], [files[0]]):
                snapshots = []
                for mode in ('0', '1'):
                    config = IndexConfig(home=base / f'home-{mode}', min_file_bytes=0,
                                         ocr_enabled=False, privacy=False)
                    config.home.mkdir(exist_ok=True)
                    embedder = HashingEmbedder()
                    db = base / f'run-{len(roots)}-{roots[0].name}-{mode}.db'
                    with Store(db, embedder.name, embedder.dim, ram_bm25=False) as store:
                        for path in files:
                            stat = path.stat()
                            store.upsert_file(str(path.resolve()), stat.st_size, stat.st_mtime, '0' * 64, 'text')
                        store.upsert_file(str(root / 'missing.txt'), 0, 0, '0' * 64, 'text')
                        store.commit()
                        with mock.patch.dict(os.environ, {'AUTOFIND_COMPACT_SCAN_PATHS': mode}):
                            stats = run_index(roots, config, store, embedder, workers=1, prune=True)
                        rows = list(map(tuple, store.conn.execute('SELECT path,kind,size,mtime,sha256 FROM files ORDER BY path')))
                        snapshots.append(((stats.scanned, stats.indexed, stats.skipped, stats.pruned, stats.failed), rows))
                self.assertEqual(snapshots[0], snapshots[1])
                self.assertIn(str(files[-1].resolve()), [row[0] for row in snapshots[1][1]])
