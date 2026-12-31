"""Deterministic query labels for the evaluator/search smoke contract."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from core.embed import HashingEmbedder
from core.evaluate import evaluate, load_labels
from core.store import Store

CONTROL_FILES = {
    "budget-2026.md": "бюджет проекта расходы квартальный график 2026 итоговый план",
    "fusion.py": (
        "def merge_ranked_search_candidates: combine candidate scores "
        "with reciprocal rank fusion"
    ),
    "order-4821.txt": "заказ подтверждён доставка сумма 4821 invoice delivery total",
    "setup.md": "ошибка сборки cannot find module react-dom npm build failure",
    "proxy.md": "настройка прокси сервера браузер соединение ошибка подключения",
    "noise.md": "garden plants watering schedule tomatoes and soil",
}


class SearchControlSetTests(unittest.TestCase):
    def test_control_queries_record_language_type_and_relevant_results(self):
        labels_path = Path(__file__).parent / "queries" / "control_smoke.json"
        labels = load_labels(labels_path)
        self.assertEqual(len(labels["queries"]), 5)

        for item in labels["queries"]:
            self.assertIn(item["language"], {"en", "ru"})
            self.assertTrue(item["file_type"].startswith("."))
            self.assertIn(f"ext:{item['file_type'][1:]}", item["q"])
            self.assertTrue(item["expected"])
            for expected in item["expected"]:
                self.assertIn(expected, CONTROL_FILES)
                self.assertTrue(expected.endswith(item["file_type"]))

    def test_search_recall_and_mrr_on_fixed_synthetic_corpus(self):
        labels_path = Path(__file__).parent / "queries" / "control_smoke.json"
        labels = load_labels(labels_path)
        with tempfile.TemporaryDirectory() as tmp:
            embedder = HashingEmbedder()
            store = Store(Path(tmp) / "index.db", embedder.name, embedder.dim)
            try:
                for position, (name, body) in enumerate(CONTROL_FILES.items(), start=1):
                    file_id = store.upsert_file(
                        str(Path(tmp) / name),
                        len(body),
                        float(position),
                        f"{position:064x}",
                        "text",
                    )
                    store.replace_chunks(file_id, [body], None)

                report = evaluate(store, embedder, labels, limit=10)

                self.assertEqual(report.n, 5)
                self.assertEqual(report.recall, 1.0)
                self.assertEqual(report.mrr, 1.0)
                self.assertTrue(all(score.rank == 1 for score in report.scores))
            finally:
                store.close()
