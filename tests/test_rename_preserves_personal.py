"""A renamed file keeps its index id, so pins/tags/notes survive the move."""

from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path

from core.embed import HashingEmbedder
from core.store import Store


class RenameTests(unittest.TestCase):
    def test_relocate_stale_keeps_id_and_personal_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old = root / "old" / "report.txt"
            new = root / "new" / "renamed.txt"
            old.parent.mkdir()
            new.parent.mkdir()
            old.write_bytes(b"same bytes")
            new.write_bytes(b"same bytes")
            digest = hashlib.sha256(b"same bytes").hexdigest()

            store = Store(root / "index.db", HashingEmbedder().name, HashingEmbedder().dim)
            try:
                file_id = store.upsert_file(str(old), 10, 1.0, digest, "text")
                self._attach_personal(store, file_id)

                # The old path disappears; the same bytes reappear elsewhere.
                old.unlink()
                moved = store.relocate_stale(digest, str(new))
                self.assertEqual(moved, file_id)

                row = store.get_file(str(new))
                self.assertIsNotNone(row)
                self.assertEqual(int(row["id"]), file_id)
                self.assertEqual(store.notes_for([file_id]), {file_id: "keep me"})
                self.assertIn(file_id, store.pinned_ids())
            finally:
                store.close()

    def test_live_copy_is_not_treated_as_a_rename(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = root / "a.txt"
            second = root / "b.txt"
            first.write_bytes(b"identical")
            second.write_bytes(b"identical")
            digest = hashlib.sha256(b"identical").hexdigest()
            store = Store(root / "index.db", HashingEmbedder().name, HashingEmbedder().dim)
            try:
                store.upsert_file(str(first), 9, 1.0, digest, "text")
                self.assertIsNone(store.relocate_stale(digest, str(second)))
                self.assertIsNotNone(store.get_file(str(first)))
            finally:
                store.close()

    @staticmethod
    def _attach_personal(store: Store, file_id: int) -> None:
        store.set_note(file_id, "keep me")
        store.set_tags([file_id], "work", True)
        from core.personal import pin
        pin(store, file_id, True)
        store.commit()
