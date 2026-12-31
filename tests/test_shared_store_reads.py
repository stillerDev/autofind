"""A shared read Store must not mix rows between concurrent SQL callers."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from core.embed import HashingEmbedder
from core.store import Store


def test_shared_read_store_preserves_parameters_and_rows(tmp_path):
    emb = HashingEmbedder()
    db = tmp_path / "synthetic.db"
    writer = Store(db, emb.name, emb.dim)
    try:
        ids = [writer.record_name_only(str(tmp_path / f"file{i}.txt"), 1, 1, "", "text")
               for i in range(2)]
        writer.commit()
    finally:
        writer.close()

    reader = Store(db, emb.name, emb.dim, readonly=True)
    barrier = Barrier(2)

    def read_rows(index):
        errors = []
        expected = ids[index]
        for _ in range(2000):
            barrier.wait(timeout=10)
            try:
                row = reader.file_by_id(expected)
                if row is None or row["id"] != expected:
                    errors.append(("wrong row", None if row is None else row["id"], expected))
            except Exception as exc:
                errors.append((type(exc).__name__, str(exc)))
        return errors

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            failures = [error for errors in pool.map(read_rows, range(2)) for error in errors]
        assert not failures, (len(failures), failures[:5])
    finally:
        reader.close()
