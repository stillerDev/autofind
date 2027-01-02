"""Bound the private-name report without changing any scanner decisions."""
from __future__ import annotations

from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.index_scan import scan_entries
from core.index_stats import SensitiveScanReport
from core.indexer import run_index
from core.store import Store


def test_report_retains_first_five_and_exact_event_count():
    report = SensitiveScanReport(bounded=True)
    expected = [(f"synthetic-{i}", "test reason") for i in range(1000)]
    for event in expected:
        report.append(event)
    assert len(report) == len(expected)
    assert report.examples() == expected[:5]
    assert len(report._items) == 5
    examples = report.examples()
    examples.clear()
    assert report.examples() == expected[:5]


def test_scan_sink_parity_for_files_directories_and_explicit_roots(tmp_path):
    root = tmp_path / "corpus"
    root.mkdir()
    for i in range(10):
        (root / f"synthetic-test-{i}.pfx").touch()
    blocked_dir = root / "credentials"
    blocked_dir.mkdir()
    (blocked_dir / "dummy.txt").write_text("synthetic ordinary fixture", encoding="utf-8")
    admitted = root / "ordinary.txt"
    admitted.write_text("synthetic report text with enough bytes to be indexed", encoding="utf-8")
    blocked: list[tuple[str, str]] = []
    cfg = IndexConfig(home=tmp_path / "profile", ocr_enabled=False)
    roots = [root, root / "synthetic-test-0.pfx"]
    originals = list(scan_entries(roots, cfg, blocked)[1])
    report = SensitiveScanReport(bounded=True)
    candidates = list(scan_entries(roots, cfg, report)[1])
    assert originals == candidates
    assert len(report) == len(blocked) == 12
    assert report.examples() == blocked[:5]


def test_index_run_preserves_report_and_never_admits_refused_paths(tmp_path, monkeypatch):
    root = tmp_path / "corpus"
    root.mkdir()
    for i in range(9):
        (root / f"synthetic-{i}.pfx").touch()
    (root / "public.txt").write_text("Synthetic public invoice report amount 123456", encoding="utf-8")
    outputs = []
    embedder = HashingEmbedder()
    for mode in ("0", "1"):
        monkeypatch.setenv("AUTOFIND_BOUNDED_SCAN_REPORT", mode)
        cfg = IndexConfig(home=tmp_path / mode, ocr_enabled=False)
        with Store(cfg.db_path, embedder.name, embedder.dim) as store:
            stats = run_index([root], cfg, store, embedder, workers=1)
            rows = [tuple(row) for row in store.conn.execute("SELECT path,sha256 FROM files ORDER BY path")]
            outputs.append((stats.sensitive, stats.sensitive_examples, stats.scanned, stats.indexed, rows))
    assert outputs[0] == outputs[1]
    count, samples, scanned, indexed, rows = outputs[1]
    assert count == 9 and len(samples) == 5 and scanned == indexed == len(rows) == 1
    assert rows[0][0].endswith("public.txt")
