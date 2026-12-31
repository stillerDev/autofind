"""Byte-weighted worker jobs and exact block-sliced document headers."""

from core import vault
from core.embed import HashingEmbedder
from core.index_pool import _job_batches
from core.scanner import FileEntry
from core.store import Store


def test_weighted_batches_preserve_order_types_and_oversized_jobs(monkeypatch):
    monkeypatch.setenv("AUTOFIND_WEIGHTED_BATCHES", "1")
    mb = 1024 * 1024
    entries = [FileEntry(f"{i}.txt", 128 * 1024, 1, "text") for i in range(75)]
    entries += [
        FileEntry("large.txt", 10 * mb, 1, "text"),
        FileEntry("document.pdf", 2 * mb, 1, "pdf"),
        FileEntry("photo.png", 2 * mb, 1, "image"),
    ]
    entries += [FileEntry(f"{i}.unknown", 50 * mb, 1, "other") for i in range(64)]
    pending = list(enumerate(entries))
    batches = list(_job_batches(pending))
    assert [job for _, _, jobs in batches for job in jobs] == pending
    for _, _, jobs in batches:
        assert len(jobs) <= 64
        if len(jobs) > 1:
            assert all(entry.kind not in ("image", "pdf") for _, entry in jobs)
            assert sum(entry.size for _, entry in jobs if entry.kind != "other") <= 2 * mb
    assert any(len(jobs) == 1 and jobs[0][1].path == "large.txt" for _, _, jobs in batches)
    assert any(
        len(jobs) == 64 and all(entry.kind == "other" for _, entry in jobs)
        for _, _, jobs in batches
    )
    monkeypatch.setenv("AUTOFIND_WEIGHTED_BATCHES", "0")
    assert len(next(_job_batches(pending))[2]) == 64


def test_header_slice_exact_across_blocks_and_overlapping_unicode(tmp_path, monkeypatch):
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    # Match the configured character-offset format, including multibyte text,
    # overlap, nonzero start and a span that crosses the 16384-char block edge.
    text = "«Отчёт 30.12.2026» " + "αβ🙂данные " * 6500
    spans = [(100, 16000), (15000, 17300), (17000, 24000), (60000, len(text))]
    from core.chunker import normalize

    text = normalize(text)
    with Store(db, e.name, e.dim) as store:
        fid = store.upsert_file(str(tmp_path / "report.txt"), len(text), 1, "digest", "text")
        store.replace_chunks(fid, text, spans)
        store.commit()
        for limit in (0, 1, 2, 3, 10):
            monkeypatch.setenv("AUTOFIND_HEADER_SLICE", "0")
            expected = store.chunk_heads(fid, limit)
            monkeypatch.setenv("AUTOFIND_HEADER_SLICE", "1")
            assert store.chunk_heads(fid, limit) == expected


def test_header_slice_exact_under_actual_seal(tmp_path, monkeypatch):
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    text = "Invoice 2026-12-30. " + "synthetic text " * 3500
    try:
        vault.install(None)
        with Store(db, e.name, e.dim) as store:
            fid = store.upsert_file(str(tmp_path / "report.txt"), len(text), 1, "digest", "text")
            store.replace_chunks(fid, text, [(0, 500), (400, 900), (800, 1500)])
            store.commit()
            monkeypatch.setenv("AUTOFIND_HEADER_SLICE", "0")
            expected = store.chunk_heads(fid)
            vault.install(vault.Vault(b"v" * 32))
            store.seal_index()
            monkeypatch.setenv("AUTOFIND_HEADER_SLICE", "1")
            assert store.chunk_heads(fid) == expected
    finally:
        vault.install(None)
