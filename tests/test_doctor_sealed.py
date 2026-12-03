"""Doctor must report the index state, not crash on an old or broken DB.

`core.doctor.collect` called `vault.store_sealed`, a function that does not
exist. Any machine with an index.db therefore got a traceback instead of the
bundle report that the release plan depends on.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from core.config import IndexConfig
from core.doctor import collect


class DoctorSealedTests(unittest.TestCase):
    def test_existing_broken_index_does_not_crash_doctor(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            home = Path(tmp)
            config = IndexConfig(home=home)
            db = home / "index.db"
            db.write_bytes(b"not a database")
            report = collect(config, db)
            self.assertIn("error", report["index"])
            self.assertFalse(report["index"]["sealed"])
            self.assertFalse(report["index"]["vault_key"])


if __name__ == "__main__":
    unittest.main()
