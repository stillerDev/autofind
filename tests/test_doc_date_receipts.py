import datetime
from unittest.mock import patch

from core import store as storage
from core.embed import HashingEmbedder
from core.index_finalize import backfill_doc_dates
from core.store import Store


def insert(s, tmp_path, name, text):
    fid = s.upsert_file(str(tmp_path / name), len(text), 1, name, "text")
    s.replace_chunks(fid, text)
    return fid


def test_negative_receipts_skip_no_date_prefix_and_advance_to_legacy_date(tmp_path):
    e = HashingEmbedder()
    with Store(tmp_path / "index.db", e.name, e.dim) as s:
        a = insert(s, tmp_path, "a.txt", "no header date here")
        b = insert(s, tmp_path, "b.txt", "another no date")
        c = insert(s, tmp_path, "c.txt", "invoice 2025-03-05 rest")
        s.commit()
        assert backfill_doc_dates(s, limit=2) == 0
        s.commit()
        assert all(
            r[0]
            for r in s.conn.execute(
                "SELECT doc_date_checked_year FROM file_rows WHERE id IN (?,?)", (a, b)
            )
        )
        assert backfill_doc_dates(s, limit=2) == 1
        s.commit()
        assert s.doc_dates([c]) == {c: "2025-03-05"}
        changes = s.conn.total_changes
        with patch.object(s, "chunk_heads", side_effect=AssertionError("already examined")):
            assert backfill_doc_dates(s, limit=2) == 0
        assert s.conn.total_changes == changes


def test_failed_probe_rotates_and_retries_and_id_reuse_is_safe(tmp_path):
    e = HashingEmbedder()
    with Store(tmp_path / "index.db", e.name, e.dim) as s:
        a = insert(s, tmp_path, "a.txt", "no date")
        b = insert(s, tmp_path, "b.txt", "report 2025-03-05")
        s.commit()
        orig = s.chunk_heads

        def fail_first(fid):
            if fid == a:
                raise OSError("synthetic decode failure")
            return orig(fid)

        with patch.object(s, "chunk_heads", side_effect=fail_first):
            assert backfill_doc_dates(s, limit=1) == 0
            s.commit()
            assert backfill_doc_dates(s, limit=1) == 1
            s.commit()
        assert s.doc_dates([b]) == {b: "2025-03-05"}
        assert (
            s.conn.execute(
                "SELECT doc_date_checked_year FROM file_rows WHERE id=?", (a,)
            ).fetchone()[0]
            == 0
        )
        assert backfill_doc_dates(s, limit=1) == 0
        s.commit()
        assert (
            s.conn.execute(
                "SELECT doc_date_checked_year FROM file_rows WHERE id=?", (a,)
            ).fetchone()[0]
            > 0
        )
        # Reuse the highest row ID after deletion; receipt isn't an ID-only mark.
        s.drop_file(b)
        s.commit()
        new = insert(s, tmp_path, "new.txt", "report 2025-04-04")
        assert new == b
        s.commit()
        for _ in range(2):
            backfill_doc_dates(s, limit=1)
            s.commit()
        assert s.doc_dates([new]) == {new: "2025-04-04"}


def test_known_date_replace_and_unknown_content_recheck(tmp_path):
    e = HashingEmbedder()
    with Store(tmp_path / "index.db", e.name, e.dim) as s:
        fid = s.upsert_file(str(tmp_path / "a.txt"), 10, 1, "data", "text")
        s.replace_chunks(fid, "no date", doc_date=None)
        s.commit()
        with patch.object(s, "chunk_heads", side_effect=AssertionError("known missing date")):
            assert backfill_doc_dates(s) == 0
        # Generic replacement without date proof resets receipt.
        s.replace_chunks(fid, "now 2025-05-06")
        s.commit()
        assert backfill_doc_dates(s) == 1
        s.commit()
        assert s.doc_dates([fid]) == {fid: "2025-05-06"}
        # Explicit missing date clears a formerly positive date in same write.
        s.replace_chunks(fid, "no longer dated", doc_date=None)
        s.commit()
        assert s.get_file(str(tmp_path / "a.txt"))["doc_date"] is None
        assert backfill_doc_dates(s) == 0


def test_negative_receipt_expires_by_year(tmp_path):
    e = HashingEmbedder()
    with Store(tmp_path / "index.db", e.name, e.dim) as s:
        fid = s.upsert_file(str(tmp_path / "a.txt"), 10, 1, "data", "text")
        s.replace_chunks(fid, "no date", doc_date=None)
        s.commit()

        class Tomorrow(datetime.date):
            @classmethod
            def today(cls):
                return datetime.date(datetime.date.today().year + 1, 1, 1)

        with (
            patch.object(storage, "date", Tomorrow),
            patch.object(s, "chunk_heads", wraps=s.chunk_heads) as probe,
        ):
            assert backfill_doc_dates(s) == 0
            s.commit()
            probe.assert_called_once_with(fid)
        assert (
            s.conn.execute(
                "SELECT doc_date_checked_year FROM file_rows WHERE id=?", (fid,)
            ).fetchone()[0]
            == Tomorrow.today().year
        )



def test_indexed_doc_date_skips_invalid_first_iso(tmp_path):
    from core.config import IndexConfig
    from core.indexer import run_index

    root = tmp_path / "corpus"
    root.mkdir()
    path = root / "invoice.txt"
    path.write_text("invalid 2025-02-31, corrected invoice date 2025-03-05. End of fixture.", encoding="utf-8")
    embedder = HashingEmbedder()
    with Store(tmp_path / "index.db", embedder.name, embedder.dim) as store:
        run_index([root], IndexConfig(home=tmp_path / "profile"), store, embedder)
        assert store.get_file(str(path))["doc_date"] == "2025-03-05"


def test_doc_dates_respect_low_sqlite_variable_budget(tmp_path):
    import sqlite3

    with Store(tmp_path / "budget.db", ram_bm25=False) as s:
        ids = []
        for i in range(12):
            fid = s.upsert_file(str(tmp_path / f"receipt-{i}.txt"), 100, i, str(i), "text")
            ids.append(fid)
            if i % 2 == 0:
                s.set_doc_date(fid, f"2025-01-{i+1:02}")
        expected = s.doc_dates(ids)
        old_limit = s.conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 3)
        try:
            assert s.doc_dates([*reversed(ids), ids[0], ids[2], 999999]) == expected
            assert s.doc_dates([]) == {}
        finally:
            s.conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, old_limit)
