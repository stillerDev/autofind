"""Indexed twin probes preserve exact-first and earliest-ID ordering."""
import random
import sqlite3

from core.index_image_dedupe import find_twin_image


def test_exact_digest_precedes_older_perceptual_match(tmp_path):
    p = tmp_path / "index.db"
    with sqlite3.connect(p) as conn:
        conn.executescript("CREATE TABLE images(id INTEGER PRIMARY KEY,path TEXT NOT NULL,sha256 BLOB,phash INTEGER); CREATE INDEX idx_images_sha ON images(sha256); CREATE INDEX idx_images_phash ON images(phash);")
        conn.executemany("INSERT INTO images VALUES(?,?,?,?)", [(1, "older perceptual", b"other", 8), (2, "exact first", b"exact", 19), (3, "exact second", b"exact", 8)])
    assert find_twin_image(p, b"exact", 8) == "exact first"
    assert find_twin_image(p, b"exact", 999, exact_only=True) == "exact first"
    assert find_twin_image(p, b"missing", 8) == "older perceptual"
    assert find_twin_image(p, b"missing", 8, exact_only=True) is None
    assert find_twin_image(p, b"missing", 999) is None
    assert find_twin_image(p, b"exact", 8, include_exact=True) == ("exact first", True)
    assert find_twin_image(p, b"missing", 8, include_exact=True) == ("older perceptual", False)
    assert find_twin_image(p, b"missing", 999, include_exact=True) is None
    assert find_twin_image(p, b"exact", 999, exact_only=True, include_exact=True) == ("exact first", True)


def test_indexed_twin_query_matches_original_collision_sort(tmp_path):
    p = tmp_path / "index.db"
    rng = random.Random(17)
    with sqlite3.connect(p) as conn:
        conn.executescript("CREATE TABLE images(id INTEGER PRIMARY KEY,path TEXT NOT NULL,sha256 BLOB,phash INTEGER); CREATE INDEX idx_images_sha ON images(sha256); CREATE INDEX idx_images_phash ON images(phash);")
        records = [(i, f"file {i}", bytes([rng.randrange(32)]), rng.randrange(9)) for i in range(1, 2001)]
        conn.executemany("INSERT INTO images VALUES(?,?,?,?)", records)
        conn.commit()
        for digest in range(35):
            for phash in range(10):
                target = bytes([digest])
                original = conn.execute("SELECT path FROM images WHERE sha256=? OR phash=? ORDER BY CASE WHEN sha256=? THEN 0 ELSE 1 END,id LIMIT 1", (target, phash, target)).fetchone()
                assert find_twin_image(p, target, phash) == (original[0] if original else None)
                original_evidence = conn.execute("SELECT path,sha256=? FROM images WHERE sha256=? OR phash=? ORDER BY CASE WHEN sha256=? THEN 0 ELSE 1 END,id LIMIT 1", (target,target,phash,target)).fetchone()
                expected = (original_evidence[0], bool(original_evidence[1])) if original_evidence else None
                assert find_twin_image(p, target, phash, include_exact=True) == expected


def test_nullable_legacy_path_preserves_perceptual_fallback(tmp_path):
    p = tmp_path / "legacy.db"
    with sqlite3.connect(p) as conn:
        conn.execute("CREATE TABLE images(id INTEGER PRIMARY KEY,path TEXT,sha256 BLOB,phash INTEGER)")
        conn.executemany("INSERT INTO images VALUES(?,?,?,?)", [(1, None, b"exact", 3), (2, "fallback", b"exact", 5)])
    assert find_twin_image(p, b"exact", 5) == "fallback"
    assert find_twin_image(p, b"exact", 5, include_exact=True) == ("fallback", False)
    assert find_twin_image(p, b"exact", 5, exact_only=True, include_exact=True) is None
