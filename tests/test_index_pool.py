from __future__ import annotations

import unittest
from concurrent.futures import FIRST_COMPLETED, Future
from unittest import mock

from core.config import IndexConfig
from core.index_pool import _completed_jobs
from core.scanner import FileEntry


class _RecordingPool:
    def __init__(self):
        self.submitted = []

    def submit(self, *args):
        future = Future()
        self.submitted.append(args)
        return future


class IndexPoolTests(unittest.TestCase):
    def test_completed_job_stream_never_exceeds_capacity(self):
        pool = _RecordingPool()
        entries = [
            (position, FileEntry(f"doc-{position}.pdf", 100, 1.0, "pdf"))
            for position in range(4)
        ]
        observed_pending = []

        def finish_one(futures, return_when):
            self.assertEqual(return_when, FIRST_COMPLETED)
            observed_pending.append(len(futures))
            finished = next(iter(futures))
            finished.set_result(None)
            return {finished}, set(futures) - {finished}

        with mock.patch("core.index_pool.wait", side_effect=finish_one):
            completed = list(_completed_jobs(pool, entries, IndexConfig(), capacity=2))

        self.assertEqual([jobs[0][0] for _, jobs in completed], [0, 1, 2, 3])
        self.assertEqual(len(pool.submitted), 4)
        self.assertLessEqual(max(observed_pending), 2)


if __name__ == "__main__":
    unittest.main()
