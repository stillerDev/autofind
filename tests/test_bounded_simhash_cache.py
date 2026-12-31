"""The opt-in SimHash cache cap changes retention, not fingerprint values."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path


class BoundedSimHashCacheTests(unittest.TestCase):
    def test_limit_and_fingerprint_match_in_isolated_processes(self):
        script = '''
import json
from core.store import _simhash, _word_hash
sample = 'Mixed Unicode \u00e9 \u03b1\u03b2 \u6c49\u5b57 repeated invoice report project document words.' * 30
before = _simhash(sample)
first = _word_hash('cache marker')
for i in range(70000):
    _word_hash(f'unique_{i}')
after = _simhash(sample)
print(json.dumps([before, after, first, _word_hash('cache marker'), _word_hash.cache_info().currsize]))
'''
        results = []
        for mode in ('0', '1'):
            env = dict(os.environ, AUTOFIND_BOUNDED_SIMHASH_CACHE=mode)
            result = subprocess.run([sys.executable, '-c', script],
                                    cwd=Path(__file__).resolve().parents[1], env=env,
                                    capture_output=True, check=True, text=True, timeout=30)
            results.append(json.loads(result.stdout))
        self.assertEqual(results[0][:4], results[1][:4])
        self.assertEqual(results[1][0], results[1][1])
        self.assertEqual(results[1][2], results[1][3])
        self.assertGreater(results[0][4], 65536)
        self.assertEqual(results[1][4], 65536)
