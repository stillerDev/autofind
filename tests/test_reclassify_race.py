import threading

import pytest

from core import scanner
from core.embed import HashingEmbedder
from core.store import Store, reclassify_kinds


def test_reclassify_holds_writer_exclusion_through_update(tmp_path, monkeypatch):
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    with Store(db, e.name, e.dim) as seed:
        old_id = seed.upsert_file(str(tmp_path / "old.png"), 1, 1, "old", "other")
    paused = threading.Event()
    release = threading.Event()
    writer_started = threading.Event()
    writer_finished = threading.Event()
    errors = []
    orig = scanner.KIND_BY_EXT

    class PausingRules(dict):
        def get(self, key, default=None):
            if key == ".png":
                paused.set()
                if not release.wait(5):
                    raise RuntimeError("test did not release reclassification")
            return super().get(key, default)

    monkeypatch.setattr(scanner, "KIND_BY_EXT", PausingRules(orig))

    def classify():
        try:
            assert reclassify_kinds(db) == 1
        except BaseException as exc:
            errors.append(exc)

    def replace():
        writer = None
        try:
            writer = Store(db, e.name, e.dim)
            writer_started.set()
            writer.drop_file(old_id)
            replacement = writer.upsert_file(str(tmp_path / "replacement.txt"), 2, 2, "new", "text")
            assert replacement == old_id  # SQLite reuses the highest deleted row id
            writer.commit()
        except BaseException as exc:
            errors.append(exc)
            if writer:
                writer.rollback()
        finally:
            if writer:
                writer.close()
            writer_finished.set()

    a = threading.Thread(target=classify)
    b = threading.Thread(target=replace)
    a.start()
    try:
        assert paused.wait(5)
        b.start()
        # Store constructor may itself require the write lock; the important
        # invariant is that replacement cannot commit until classify resumes.
        completed_while_paused = writer_finished.wait(0.35)
    finally:
        release.set()
        a.join(5)
        if b.ident is not None:
            b.join(5)
    assert not a.is_alive() and not b.is_alive() and not errors
    assert not completed_while_paused
    assert writer_started.is_set() and writer_finished.is_set()
    with Store(db, e.name, e.dim, readonly=True) as reader:
        row = reader.get_file(str(tmp_path / "replacement.txt"))
        assert row["kind"] == "text" and row["id"] == old_id


def test_reclassify_rolls_back_and_releases_writer_lock_on_failure(tmp_path, monkeypatch):
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    with Store(db, e.name, e.dim) as seed:
        seed.upsert_file(str(tmp_path / "old.png"), 1, 1, "old", "other")

    class BrokenRules(dict):
        def get(self, key, default=None):
            raise RuntimeError("synthetic classifier failure")

    monkeypatch.setattr(scanner, "KIND_BY_EXT", BrokenRules(scanner.KIND_BY_EXT))
    with pytest.raises(RuntimeError, match="synthetic classifier failure"):
        reclassify_kinds(db)
    with Store(db, e.name, e.dim) as writer:
        assert writer.get_file(str(tmp_path / "old.png"))["kind"] == "other"
        writer.upsert_file(str(tmp_path / "new.txt"), 1, 2, "new", "text")
